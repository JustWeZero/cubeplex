from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import func, select
from sqlmodel import col

from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentInstance,
    AgentPolicy,
    AgentRevision,
    OrganizationAgent,
)
from cubeplex.repositories.agent_access import distributed, policy_permits
from cubeplex.repositories.base import ScopedRepository
from cubeplex.services.agent_distribution import AgentDistribution


def workflow_constraints(fields: list[Any], mapping: dict[str, str]) -> dict[str, dict[str, Any]]:
    types = {
        "text-input": "string",
        "paragraph": "string",
        "select": "string",
        "checkbox": "boolean",
        "boolean": "boolean",
        "number": "number",
    }
    result: dict[str, dict[str, Any]] = {}
    for field in fields:
        if not isinstance(field, dict) or len(field) != 1:
            continue
        widget, spec = next(iter(field.items()))
        if widget not in types or not isinstance(spec, dict):
            continue
        remote = spec.get("variable")
        required = spec.get("required")
        if not isinstance(remote, str) or not isinstance(required, bool):
            continue
        name = mapping.get(remote, remote)
        if not name or len(name) > 128:
            continue
        item: dict[str, Any] = {"type": types[widget], "required": required}
        limit = spec.get("max_length")
        if type(limit) is int and limit >= 0:
            item["max_length"] = limit
        options = spec.get("options")
        if (
            widget == "select"
            and isinstance(options, list)
            and all(isinstance(v, str) and len(v) <= 256 for v in options)
        ):
            item["enum"] = options
        result[name] = item
    return result


def single_run(data: dict[str, Any]) -> dict[str, Any] | None:
    protocol = data.get("protocol")
    check = data.get("last_check") or {}
    if not check.get("reachable") or check.get("error"):
        return None
    caps = check.get("capabilities", {})
    if protocol == "workflow" and caps.get("mode") == "workflow":
        fields = RoleRepository.workflow_inputs(data)["input_constraints"]
        if len(fields) != len(caps.get("user_input_form", [])):
            return None
        return {"protocol": protocol, "fields": fields}
    if protocol == "a2a" and caps.get("matching_interface") and caps.get("agent_card"):
        modes = caps.get("a2a", {})
        if "text/plain" in modes.get("inputs", []) and (
            not modes.get("outputs") or "text/plain" in modes["outputs"]
        ):
            return {"protocol": protocol, "fields": {}}
    if protocol == "hermes" and caps.get("run_submission") and caps.get("run_status"):
        return {"protocol": protocol, "fields": {}}
    return None


class RoleRepository(ScopedRepository[AgentDefinition]):
    model = AgentDefinition

    async def catalog(
        self, kind: str, *, distributed_only: bool = False
    ) -> AsyncIterator[AgentDefinition]:
        source = col(AgentDefinition.source_agent_id)
        active = source.in_(
            select(col(OrganizationAgent.id)).where(
                col(OrganizationAgent.kind) == kind, distributed(self.org_id, self.workspace_id)
            )
        )
        query = self._scoped_select().where(
            AgentDefinition.kind == kind,
            active if distributed_only else source.is_(None) | active,
        )
        cursor = ""
        key = col(AgentDefinition.id)
        while True:
            page = (
                await self.session.scalars(query.where(key > cursor).order_by(key).limit(100))
            ).all()
            for row in page:
                yield row
            if len(page) < 100:
                return
            cursor = page[-1].id

    @staticmethod
    def workflow_inputs(data: dict[str, Any]) -> dict[str, Any]:
        if data["protocol"] not in ("workflow", "chatflow", "agent"):
            return {}
        check = data["last_check"]
        fields = check["capabilities"].get("user_input_form", [])
        constraints = workflow_constraints(fields, data.get("input_mapping", {}))
        if data["protocol"] == "agent" and data.get("allow_attachment"):
            for field in fields:
                widget, spec = next(iter(field.items()))
                if widget in ("file", "file-list"):
                    constraints[spec["variable"]] = {"type": widget, "required": spec["required"]}
        mapping = data.get("input_mapping", {})
        for remote, description in data.get("field_descriptions", {}).items():
            local = mapping.get(remote, remote)
            if local in constraints:
                constraints[local]["description"] = description
        return {"input_fields": list(constraints), "input_constraints": constraints}

    async def published(
        self,
        actor: str,
        after: str,
        limit: int,
        allowed: list[str] | None = None,
        revisions: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Expose only the public fields of the revision a new assignment would use."""
        if allowed is None:
            await AgentDistribution(self.session, self.org_id, self.workspace_id).refresh_catalog(
                actor
            )
        snapshot = col(AgentRevision.snapshot)
        selected = (
            col(AgentRevision.id).in_(list(revisions.values()))
            if revisions is not None
            else col(AgentRevision.id) == AgentDefinition.active_revision_id
        )

        rows = await self.session.execute(
            select(
                col(AgentDefinition.id).label("agent_id"),
                col(AgentRevision.version),
                col(AgentDefinition.kind),
                snapshot.label("snapshot"),
                snapshot["name"].as_string().label("name"),
                func.left(snapshot["description"].as_string(), 300).label("description"),
                snapshot["input_schema"]["properties"].label("input_fields"),
                snapshot["output_schema"]["properties"].label("output_fields"),
            )
            .join(AgentRevision, (col(AgentRevision.agent_id) == AgentDefinition.id) & selected)
            .join(AgentPolicy, col(AgentPolicy.agent_id) == AgentDefinition.id)
            .where(
                col(AgentDefinition.org_id) == self.org_id,
                col(AgentDefinition.workspace_id) == self.workspace_id,
                col(AgentRevision.org_id) == self.org_id,
                col(AgentRevision.workspace_id) == self.workspace_id,
                col(AgentRevision.agent_id) == AgentDefinition.id,
                policy_permits(self.org_id, self.workspace_id, actor),
                col(AgentDefinition.id).in_(allowed)
                if allowed is not None
                else col(AgentDefinition.kind) == "native",
                col(AgentDefinition.kind).in_(
                    ["native", "external", "trial_native", "trial_external"]
                ),
                col(AgentDefinition.id) > after,
            )
            .order_by(col(AgentDefinition.id))
            .limit(limit)
        )
        published = []
        for row in rows.mappings():
            item = dict(row)
            # Do not disclose schema defaults, examples or instructions in discovery.
            for key in ("input_fields", "output_fields"):
                properties = item.pop(key)
                if isinstance(properties, dict):
                    item[key] = [name for name in properties if len(name) <= 64][:10]
            data = item.pop("snapshot")
            if item["kind"].startswith("trial_"):
                item["kind"] = item["kind"].removeprefix("trial_")
            if item["kind"] == "external":
                item.update(self.workflow_inputs(data))
            published.append(item)
        return published

    async def for_use(
        self, agent_id: str, actor: str, conversation: str | None = None
    ) -> AgentDefinition | None:
        role = await self.get(agent_id)
        if role and role.kind.startswith("trial_"):
            if (
                not conversation
                or role.draft["conversation"] != conversation
                or not (await self.policy(role.id)).permits(actor)
            ):
                return None
            return role.model_copy(
                update={
                    "kind": role.kind.removeprefix("trial_"),
                    "source_agent_id": role.draft["source"],
                }
            )
        if role and role.source_agent_id:
            return await AgentDistribution(self.session, self.org_id, self.workspace_id).resolve(
                role.source_agent_id, actor
            )
        return await self.locked(agent_id)

    async def locked(self, agent_id: str) -> AgentDefinition | None:
        stmt = (
            self._scoped_select()
            .where(col(AgentDefinition.id) == agent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def policy(self, agent_id: str) -> AgentPolicy:
        local = await self.local_policy(agent_id)
        role = await self.get(agent_id)
        if role and role.kind.startswith("trial_"):
            effective = local.model_copy()
            (actor,) = local.allowed_user_ids
            effective.enabled = bool(
                await self.session.scalar(
                    select(col(AgentPolicy.id)).where(
                        col(AgentPolicy.id) == local.id,
                        policy_permits(self.org_id, self.workspace_id, actor),
                    )
                )
            )
            return effective
        source_id = role.source_agent_id if role else None
        if not source_id:
            return local
        # A detached copy prevents persisting the intersection over the local restriction.
        effective = local.model_copy()
        source = await self.session.scalar(
            select(OrganizationAgent)
            .where(
                col(OrganizationAgent.id) == source_id, distributed(self.org_id, self.workspace_id)
            )
            .execution_options(populate_existing=True)
        )
        if not source:
            effective.enabled = False
            effective.allowed_tools = []
        elif source.member_access != "all":
            effective.allowed_user_ids = [
                uid
                for uid in source.allowed_user_ids
                if source.member_access == "selected" and local.permits(uid)
            ]
            effective.member_access = "selected" if effective.allowed_user_ids else "none"
        return effective

    async def local_policy(self, agent_id: str) -> AgentPolicy:
        return (
            await self.session.execute(
                select(AgentPolicy)
                .execution_options(populate_existing=True)
                .where(
                    col(AgentPolicy.org_id) == self.org_id,
                    col(AgentPolicy.workspace_id) == self.workspace_id,
                    col(AgentPolicy.agent_id) == agent_id,
                )
            )
        ).scalar_one()

    async def revision(self, agent_id: str, revision_id: str) -> AgentRevision:
        return (
            await self.session.execute(
                select(AgentRevision).where(
                    col(AgentRevision.org_id) == self.org_id,
                    col(AgentRevision.workspace_id) == self.workspace_id,
                    col(AgentRevision.agent_id) == agent_id,
                    col(AgentRevision.id) == revision_id,
                )
            )
        ).scalar_one()

    async def revisions(self, agent_id: str) -> list[AgentRevision]:
        return list(
            await self.session.scalars(
                select(AgentRevision)
                .where(
                    col(AgentRevision.org_id) == self.org_id,
                    col(AgentRevision.workspace_id) == self.workspace_id,
                    col(AgentRevision.agent_id) == agent_id,
                )
                .where(col(AgentRevision.version) > 0)
                .order_by(col(AgentRevision.version).desc())
            )
        )


class InstanceRepository(ScopedRepository[AgentInstance]):
    model = AgentInstance

    async def for_actor(self, conversation_id: str, user_id: str) -> list[AgentInstance]:
        return list(
            await self.session.scalars(
                self._scoped_select()
                .where(
                    col(AgentInstance.conversation_id) == conversation_id,
                    col(AgentInstance.actor_user_id) == user_id,
                )
                .order_by(col(AgentInstance.created_at).desc())
            )
        )
