"""Rebuild approval from current, locked rows before extending any grant."""

import hashlib
import json
from typing import Literal

from fastapi import HTTPException
from sqlmodel import col, select

from cubeplex.llm.direct import DirectModel, resolve_direct_model
from cubeplex.models import Credential, Workspace
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy, OrganizationAgent
from cubeplex.models.external_connection import OrganizationConnection
from cubeplex.models.sandbox_env import AgentEnv
from cubeplex.services.agent_profiles import Data, Id, Profiles, Strict
from cubeplex.services.profile_resources import Resources


class Target(Strict):
    scope: Literal["all", "selected"]
    workspace_ids: list[Id] = []
    revision_id: Id


class Confirm(Target):
    token: str
    confirmed_ids: list[Id] = []


async def check_references(
    s: Profiles, owner: OrganizationAgent, data: Data, resources: Resources
) -> Data:
    evidence: Data = {}
    if data.get("protocol"):
        try:
            await s.specialist_token(owner, data)
        except ValueError:
            resources.invalid.add(owner.id)
    if key := data.get("connection_id"):
        pair = (
            await s.db.execute(
                select(OrganizationConnection, Credential.value_revision)
                .join(Credential, col(Credential.id) == OrganizationConnection.credential_id)
                .where(
                    OrganizationConnection.id == key,
                    OrganizationConnection.org_id == s.org,
                    Credential.org_id == s.org,
                    Credential.kind == "agent_adapter",
                    Credential.name == key,
                )
                .with_for_update()
            )
        ).first()
        if not pair or not pair[0].settings.get("enabled"):
            resources.invalid.add(key)
        else:
            evidence[key] = [pair[0].revision, pair[1]]
    if data.get("model"):
        selected = DirectModel.model_validate(data["model"])
        try:
            model = await resolve_direct_model(s.db, s.org, s.backend, selected)
            evidence[selected.model_id] = [
                model.model.configuration_fingerprint,
                model.model.evidence_revision,
                model.provider.credential_revision,
            ]
        except ValueError:
            resources.invalid.add(selected.model_id)
    for entry in data.get("env_ids", []):
        revision = await s.db.scalar(
            select(Credential.value_revision)
            .join(AgentEnv, col(AgentEnv.credential_id) == Credential.id)
            .where(
                AgentEnv.org_id == s.org,
                AgentEnv.source_id == owner.id,
                AgentEnv.id == entry,
                Credential.org_id == s.org,
            )
            .with_for_update()
        )
        if revision is None:
            resources.invalid.add(entry)
        evidence[entry] = revision
    return evidence


async def distribution(s: Profiles, row: OrganizationAgent, target: Target) -> Data:
    if row.active_revision_id != target.revision_id:
        raise HTTPException(409, "Publication changed. Preview again.")
    if target.scope == "all" and target.workspace_ids:
        raise HTTPException(422, "All includes current and future workspaces")
    query = select(Workspace.id).where(
        Workspace.org_id == s.org,
        col(Workspace.archived_at).is_(None),
        col(Workspace.deletion_pending_at).is_(None),
    )
    if target.scope == "selected":
        query = query.where(col(Workspace.id).in_(target.workspace_ids))
    ids = list(await s.db.scalars(query.order_by(col(Workspace.id)).with_for_update()))
    if target.scope == "selected" and set(ids) != set(target.workspace_ids):
        raise HTTPException(409 if isinstance(target, Confirm) else 404, "Workspace unavailable")
    plan: dict[str, list[Data]] = {ws: [] for ws in ids}
    if target.scope == "all":
        plan["future"] = []
    snapshot = (await s.history(row))[0].snapshot
    required = set()
    workers = []
    resources = Resources(s.db, s.org)
    await resources.load(snapshot)
    evidence = [await check_references(s, row, snapshot, resources)]
    for key in sorted(snapshot.get("worker_ids", [])):
        worker = await s.sources.locked(key)
        workers.append(worker)
        if worker.active_revision_id:
            version = (await s.history(worker))[0].snapshot
            await resources.load(version)
            evidence.append(await check_references(s, worker, version, resources))
        for ws, deps in plan.items():
            status = (
                "satisfied"
                if worker.distribution == "all" or ws in worker.workspace_ids
                else "grantable"
            )
            policy = await s.db.scalar(
                select(AgentPolicy)
                .join(AgentDefinition, col(AgentPolicy.agent_id) == AgentDefinition.id)
                .where(
                    AgentDefinition.org_id == s.org,
                    AgentDefinition.workspace_id == ws,
                    AgentDefinition.source_agent_id == key,
                    AgentPolicy.org_id == s.org,
                    AgentPolicy.workspace_id == ws,
                )
                .with_for_update()
            )
            if policy and (not policy.enabled or policy.member_access not in ("all", None)):
                evidence.append(
                    {
                        key: [
                            ws,
                            policy.enabled,
                            policy.member_access,
                            sorted(policy.allowed_user_ids),
                        ]
                    }
                )
            if (
                not worker.enabled
                or not worker.active_revision_id
                or (policy and (not policy.enabled or policy.member_access == "none"))
            ):
                status = "unavailable"
            if status == "grantable":
                required.add(key)
            deps.append(
                {
                    "id": key,
                    "kind": "worker",
                    "status": status,
                    "revision_id": worker.active_revision_id,
                    "policy_revision": worker.policy_revision,
                }
            )
    grants = []
    for ws, deps in plan.items():
        for dep in await resources.inspect(ws):
            deps.append(dep)
            if dep.get("needs_grant") or dep["status"] == "grantable":
                required.add(dep["id"])
                grants.append((ws, dep["id"]))
    token = hashlib.sha256(
        json.dumps(
            [row.id, row.policy_revision, target.revision_id, target.scope, plan, evidence],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    if isinstance(target, Confirm):
        if token != target.token:
            raise HTTPException(409, "Dependencies changed. Preview again.")
        if required != set(target.confirmed_ids) or any(
            dep["status"] == "unavailable" for deps in plan.values() for dep in deps
        ):
            raise HTTPException(422, "Confirm missing dependencies or repair unavailable resources")
        for ws, resource in grants:
            resources.grant(ws, resource, s.actor)
        for worker in workers:
            if worker.id in required:
                await s.sources.distribute(
                    worker.id,
                    target.scope,
                    [] if target.scope == "all" else sorted(set(worker.workspace_ids + ids)),
                )
        await s.sources.distribute(row.id, target.scope, ids if target.scope == "selected" else [])
        return await s.save(row)
    return {"token": token, "workspaces": plan}
