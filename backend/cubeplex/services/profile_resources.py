"""Resolve pinned IDs; no lookup by display name or implicit promotion of private installs."""

import json
from hashlib import sha256
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.mcp.dependencies import effective_connector_service
from cubeplex.mcp.effective import MCPRuntimeConnectorSpec
from cubeplex.models.mcp import (
    MCPConnector,
    MCPConnectorTemplate,
    MCPConnectorTemplateSettings,
    MCPCredentialGrant,
    MCPWorkspaceConnectorState,
)
from cubeplex.models.skill import (
    OrgPreinstalledTombstone,
    OrgSkillInstall,
    Skill,
    SkillVersion,
    WorkspaceSkillBinding,
)
from cubeplex.services.agent_capabilities import skill_catalog, tool_identities

Data = dict[str, Any]


class Resources:
    def __init__(self, db: AsyncSession, org: str):
        self.db, self.org = db, org
        self.connectors: dict[str, MCPConnector] = {}
        self.skills: dict[str, OrgSkillInstall] = {}
        self.invalid: set[str] = set()
        self.identities: dict[str, str] = {}
        self.versions: dict[str, str] = {}

    async def load(self, data: Data, private_ws: str | None = None) -> None:
        for version in sorted(data.get("skill_version_ids", [])):
            query = (
                select(OrgSkillInstall, Skill)
                .join(Skill, col(Skill.id) == OrgSkillInstall.skill_id)
                .join(SkillVersion, col(SkillVersion.skill_id) == Skill.id)
                .where(
                    OrgSkillInstall.org_id == self.org,
                    SkillVersion.id == version,
                    SkillVersion.version == OrgSkillInstall.installed_version,
                    col(Skill.deprecated_at).is_(None),
                    col(OrgSkillInstall.workspace_id).is_(None)
                    | (col(OrgSkillInstall.workspace_id) == private_ws),
                    ~select(OrgPreinstalledTombstone.skill_id)
                    .where(
                        OrgPreinstalledTombstone.org_id == self.org,
                        OrgPreinstalledTombstone.skill_id == Skill.id,
                    )
                    .exists(),
                )
                .with_for_update()
            )
            pair = (await self.db.execute(query)).first()
            if not pair:
                self.invalid.add(version)
                continue
            install, skill = pair
            self.skills[version] = install
            self.versions[skill.name] = version
        selected: dict[str, set[str]] = {}
        for tool in data.get("mcp_tools", []):
            selected.setdefault(tool["connector_id"], set()).add(tool["name"])
        specs = []
        for key, names in sorted(selected.items()):
            query_mcp = (
                select(MCPConnector)
                .join(
                    MCPConnectorTemplate, col(MCPConnectorTemplate.id) == MCPConnector.template_id
                )
                .where(
                    MCPConnector.org_id == self.org,
                    MCPConnector.id == key,
                    MCPConnector.status == "active",
                    MCPConnectorTemplate.status == "active",
                    col(MCPConnectorTemplate.workspace_id) == private_ws
                    if not private_ws
                    else col(MCPConnectorTemplate.workspace_id).is_(None)
                    | (col(MCPConnectorTemplate.workspace_id) == private_ws),
                    col(MCPConnectorTemplate.org_id).is_(None)
                    | (col(MCPConnectorTemplate.org_id) == self.org),
                    ~select(MCPConnectorTemplateSettings.id)
                    .where(
                        MCPConnectorTemplateSettings.org_id == self.org,
                        MCPConnectorTemplateSettings.template_id == MCPConnector.template_id,
                        MCPConnectorTemplateSettings.disabled,
                    )
                    .exists(),
                )
                .with_for_update()
            )
            connector = await self.db.scalar(query_mcp)
            if not connector or not names.issubset(t.get("name") for t in connector.tools_cache):
                self.invalid.add(key)
                continue
            self.connectors[key] = connector
            specs.append(
                MCPRuntimeConnectorSpec(
                    connector_id=key,
                    name=connector.name,
                    server_url=connector.server_url,
                    transport=connector.transport,
                    auth_method="none",
                    grant_scope=None,
                    credential_id=None,
                    refresh_credential_id=None,
                    tool_citations={},
                    tools_cache=[t for t in connector.tools_cache if t.get("name") in names],
                )
            )
        identities = tool_identities(specs)
        if data.get("mcp_identities", identities) != identities:
            self.invalid.update(selected)
        self.identities.update(identities)

    async def validate(self, ws: str | None, actor: str) -> None:
        if self.invalid:
            raise ValueError("Pinned MCP tool or skill unavailable")
        if not ws:
            return
        if self.connectors:
            specs = await effective_connector_service(self.db, self.org).list_runtime_specs(
                ws, actor
            )
            current = tool_identities(specs)
            if any(current.get(k) != v for k, v in self.identities.items()):
                raise ValueError("Authorize the selected connector in workspace settings")
        for name, version in self.versions.items():
            skill = await skill_catalog(self.db).find_enabled_by_name(
                ws, org_id=self.org, name=name
            )
            if not skill or skill.skill_version_id != version:
                raise ValueError("Enable the selected skill in workspace settings")

    async def inspect(self, ws: str) -> list[Data]:
        result: list[Data] = [
            {"id": key, "kind": "resource", "status": "unavailable"} for key in sorted(self.invalid)
        ]
        for key, install in self.skills.items():
            binding = (
                await self.db.get(WorkspaceSkillBinding, (ws, install.id), with_for_update=True)
                if ws != "future"
                else None
            )
            status = (
                "satisfied"
                if (binding.enabled if binding else install.auto_bind)
                else "unavailable"
                if binding
                else "grantable"
            )
            result.append({"id": key, "kind": "skill", "status": status, "revision_id": install.id})
        for key, c in self.connectors.items():
            state = await self.db.scalar(
                select(MCPWorkspaceConnectorState)
                .where(
                    MCPWorkspaceConnectorState.org_id == self.org,
                    MCPWorkspaceConnectorState.connector_id == key,
                    MCPWorkspaceConnectorState.workspace_id == ws,
                )
                .with_for_update()
            )
            enabled = state.enabled if state else ws == "future" and c.auto_enroll_new_workspaces
            policy = state.credential_policy if state else c.default_credential_policy
            status = "satisfied" if enabled else "grantable"
            template = await self.db.get(MCPConnectorTemplate, c.template_id)
            if template and set(template.supported_auth_methods) - {"none"}:
                if policy == "user":
                    status = "personal"
                elif not await self.db.scalar(
                    select(MCPCredentialGrant.id)
                    .where(
                        MCPCredentialGrant.org_id == self.org,
                        MCPCredentialGrant.connector_id == key,
                        MCPCredentialGrant.grant_scope == policy,
                        MCPCredentialGrant.grant_status == "valid",
                        MCPCredentialGrant.workspace_id == (ws if policy == "workspace" else None),
                    )
                    .with_for_update()
                ):
                    status = "unavailable"
            if state and not state.enabled:
                status = "unavailable"
            fingerprint = sha256(
                json.dumps(
                    [c.id, c.server_url, c.tools_cache, policy, enabled], sort_keys=True
                ).encode()
            ).hexdigest()
            result.append(
                {
                    "id": key,
                    "kind": "mcp",
                    "status": status,
                    "revision_id": fingerprint,
                    "needs_grant": not enabled and status != "unavailable",
                }
            )
        return result

    def grant(self, ws: str, key: str, actor: str) -> None:
        if key in self.skills:
            install = self.skills[key]
            if ws == "future":
                install.auto_bind = True
            else:
                self.db.add(
                    WorkspaceSkillBinding(
                        org_id=self.org, workspace_id=ws, org_skill_install_id=install.id
                    )
                )
        else:
            connector = self.connectors[key]
            if ws == "future":
                connector.auto_enroll_new_workspaces = True
            else:
                self.db.add(
                    MCPWorkspaceConnectorState(
                        org_id=self.org,
                        workspace_id=ws,
                        connector_id=key,
                        credential_policy=connector.default_credential_policy,
                        enablement_source="admin_auto",
                        updated_by_user_id=actor,
                    )
                )
