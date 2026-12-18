from datetime import UTC, datetime

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.sql import Select
from sqlmodel import col

from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.models import Conversation
from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentPolicy,
    AgentRevision,
    OrganizationAgent,
    OrganizationAgentRevision,
    SupervisorTrial,
)
from cubeplex.models.conversation_participant import ConversationParticipant
from cubeplex.services.agent_profiles import Data, Definition, Profile, Profiles, Strict, draft_of
from cubeplex.services.conversation_execution import (
    ConversationExecutionService,
    ExecutionConflictError,
    ExecutionRevokedError,
    MessageRoute,
    UserMessageIntent,
    WorkerQueueFullError,
)
from cubeplex.utils.time import utc_isoformat


class TrialMessage(Strict):
    client_message_id: str = Field(min_length=1, max_length=128)
    draft_version: int = Field(ge=1)
    content: str
    attachments: list[str] = []


def describe(trial: SupervisorTrial) -> Data:
    return {
        "trial_id": trial.id,
        "conversation_id": trial.conversation_id,
        "draft_version": trial.draft_version,
        "created_at": utc_isoformat(trial.created_at),
    }


class Trials:
    def __init__(self, s: Profiles, row: Definition):
        self.s = s
        self.row = row
        assert s.ws
        self.ws = s.ws

    def query(self) -> Select[tuple[SupervisorTrial]]:
        stmt = select(SupervisorTrial).filter_by(
            org_id=self.s.org,
            workspace_id=self.s.ws,
            actor_user_id=self.s.actor,
        )
        if isinstance(self.row, OrganizationAgent):
            return stmt.join(
                AgentDefinition, col(SupervisorTrial.agent_id) == AgentDefinition.id
            ).where(
                col(AgentDefinition.kind) == "trial_supervisor",
                col(AgentDefinition.draft)["source"].as_string() == self.row.id,
            )
        return stmt.filter_by(agent_id=self.row.id)

    async def get(self, key: str) -> SupervisorTrial:
        trial = await self.s.db.scalar(self.query().where(col(SupervisorTrial.id) == key))
        if not trial or (
            isinstance(self.row, OrganizationAgent)
            and not (await self.s.roles.policy(trial.agent_id)).permits(self.s.actor)
        ):
            raise HTTPException(404)
        return trial

    async def history(self, before: str | None) -> list[Data]:
        stmt = self.query()
        if before:
            stmt = stmt.where(col(SupervisorTrial.id) < before)
        rows = await self.s.db.scalars(stmt.order_by(col(SupervisorTrial.id).desc()).limit(50))
        return [describe(row) for row in rows]

    async def bind_source(
        self, source: OrganizationAgent, conversation: str, data: Data
    ) -> AgentDefinition:
        s = self.s
        # Keep the distribution FK empty. Only an exact trial conversation can
        # resolve this internal kind to a usable role.
        role = AgentDefinition(
            org_id=s.org,
            workspace_id=self.ws,
            kind="trial_" + source.kind,
            draft_version=source.draft_version,
            draft={
                "source": source.id,
                "conversation": conversation,
                "policy_revision": source.policy_revision,
            },
        )
        s.db.add(role)
        await s.db.flush()
        s.db.add(
            AgentPolicy(
                org_id=s.org,
                workspace_id=self.ws,
                agent_id=role.id,
                member_access="selected",
                allowed_user_ids=[s.actor],
                allowed_tools=data.get("tools", []),
            )
        )
        await s.db.flush()
        if not (await s.roles.policy(role.id)).permits(s.actor):
            raise HTTPException(403, "Trial access denied")
        return role

    async def organization_snapshot(
        self, source: OrganizationAgent, conversation: str
    ) -> tuple[AgentDefinition, Data]:
        s = self.s
        draft = draft_of(source.draft)
        assert isinstance(draft, Profile)
        if (
            not draft.policy.enabled
            or draft.policy.member_access == "none"
            or (
                draft.policy.member_access == "selected"
                and s.actor not in draft.policy.allowed_user_ids
            )
        ):
            raise HTTPException(403)
        # Check resources as the tester in the target workspace. Resolve the
        # candidates below without asking the distribution service for a grant.
        data = await s.checked(source, draft.model_copy(update={"worker_ids": []}))
        bindings = {}
        for key in sorted(draft.worker_ids):
            if key in bindings:
                raise HTTPException(422, "Duplicate worker")
            try:
                worker = await s.sources.locked(key)
            except LookupError as exc:
                raise HTTPException(422, "Unknown worker") from exc
            if worker.kind not in ("native", "external") or not worker.active_revision_id:
                raise HTTPException(422, "Publish the worker first")
            pinned = await s.db.get(OrganizationAgentRevision, worker.active_revision_id)
            if not pinned or pinned.agent_id != worker.id:
                raise HTTPException(422)
            snapshot = await s.checked(worker, draft_of(pinned.snapshot))
            if snapshot.get("mcp_identities") != pinned.snapshot.get("mcp_identities"):
                raise HTTPException(422, "Worker MCP tools changed")
            role = await self.bind_source(worker, conversation, pinned.snapshot)
            revision = AgentRevision(
                org_id=s.org,
                workspace_id=self.ws,
                agent_id=role.id,
                version=-1,
                name=pinned.name,
                notes="",
                snapshot=pinned.snapshot,
                source_revision_id=pinned.id,
            )
            role.active_revision_id = revision.id
            s.db.add(revision)
            bindings[key] = role.id
        data.update(worker_ids=draft.worker_ids, trial_workers=bindings)
        data["risk_rules"].update(
            {bindings[k]: v for k, v in draft.risk_rules.items() if k in bindings}
        )
        return await self.bind_source(source, conversation, data), data

    async def start(self, body: TrialMessage) -> SupervisorTrial:
        s, row = self.s, self.row
        prior = await s.db.scalar(
            self.query().where(col(SupervisorTrial.client_message_id) == body.client_message_id)
        )
        if prior:
            return prior
        draft = draft_of(row.draft)
        conv = Conversation(
            org_id=s.org,
            workspace_id=self.ws,
            creator_user_id=s.actor,
            title=draft.name,
            multi_agent=True,
        )
        if isinstance(row, OrganizationAgent):
            row, data = await self.organization_snapshot(row, conv.id)
        else:
            data = await s.checked(row, draft)
        conv.superagent_id = row.id
        # Instances reference real immutable revisions. Reserve negative versions for
        # trial-only snapshots, never reachable from publication or restore.
        minimum = await s.db.scalar(
            select(func.min(col(AgentRevision.version))).where(
                col(AgentRevision.agent_id) == row.id
            )
        )
        revision = AgentRevision(
            org_id=s.org,
            workspace_id=self.ws,
            agent_id=row.id,
            version=min(0, minimum or 0) - 1,
            name=draft.name,
            notes="",
            snapshot=data,
        )
        trial = SupervisorTrial(
            org_id=s.org,
            workspace_id=self.ws,
            actor_user_id=s.actor,
            agent_id=row.id,
            draft_version=row.draft_version,
            client_message_id=body.client_message_id,
            conversation_id=conv.id,
            revision_id=revision.id,
        )
        conv.attributes = {"trial_id": trial.id}
        s.db.add_all([revision, conv])
        await s.db.flush()
        s.db.add(
            ConversationParticipant(
                org_id=s.org,
                workspace_id=self.ws,
                conversation_id=conv.id,
                user_id=s.actor,
            )
        )
        s.db.add(trial)
        await s.db.flush()
        return trial

    async def send(self, body: TrialMessage, key: str | None = None) -> Data:
        s, row = self.s, self.row
        if body.draft_version != row.draft_version:
            raise HTTPException(409, "Draft changed")
        trial = await self.get(key) if key else await self.start(body)
        if trial.draft_version != body.draft_version:
            raise HTTPException(409, "Start a new trial")
        route = MessageRoute()
        if key:
            from cubeplex.repositories.agent_role import InstanceRepository

            instances = await InstanceRepository(
                s.db, org_id=s.org, workspace_id=self.ws
            ).for_actor(trial.conversation_id, s.actor)
            route.recipient_instance_id = next(
                i.id for i in instances if i.agent_id == "supervisor"
            )
        service = ConversationExecutionService(s.db, org_id=s.org, workspace_id=self.ws)
        try:
            result = await service.admit_user_message(
                conversation_id=trial.conversation_id,
                actor_user_id=s.actor,
                namespace="web",
                source_id="trial:" + body.client_message_id,
                trial_id=trial.id,
                profile_revision_id=trial.revision_id,
                route=route,
                intent=UserMessageIntent(
                    content=body.content, attachment_ids=tuple(body.attachments)
                ),
                snapshot=await load_llm_snapshot(s.db, s.org, s.backend),
                backend=s.backend,
                now=datetime.now(UTC),
            )
        except WorkerQueueFullError as exc:
            raise HTTPException(429) from exc
        except (ExecutionConflictError, ExecutionRevokedError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        attempt = result.attempt
        assert attempt
        conv = await s.db.get(Conversation, trial.conversation_id)
        assert conv
        response = {
            **describe(trial),
            "task_id": attempt.task_id,
            "attempt_id": attempt.id,
            "cursor": str(conv.event_cursor),
        }
        await s.db.commit()
        return response
