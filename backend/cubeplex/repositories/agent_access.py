"""Shared live authorization predicates for discovery, SSE and delivery evidence."""

from sqlalchemy import ColumnElement, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, aliased
from sqlmodel import col

from cubeplex.models import ExecutionAttempt, Membership, OrganizationMembership, Workspace
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy, OrganizationAgent


def distributed(org: str, ws: str) -> ColumnElement[bool]:
    return and_(
        col(OrganizationAgent.org_id) == org,
        col(OrganizationAgent.enabled),
        col(OrganizationAgent.active_revision_id).is_not(None),
        or_(
            col(OrganizationAgent.distribution) == "all",
            and_(
                col(OrganizationAgent.distribution) == "selected",
                cast(col(OrganizationAgent.workspace_ids), JSONB).contains([ws]),
            ),
        ),
        select(col(Workspace.id))
        .where(
            col(Workspace.org_id) == org,
            col(Workspace.id) == ws,
            col(Workspace.archived_at).is_(None),
            col(Workspace.deletion_pending_at).is_(None),
        )
        .correlate(None)
        .exists(),
    )


def source_permits(org: str, ws: str, actor: str) -> ColumnElement[bool]:
    return and_(
        distributed(org, ws),
        or_(
            col(OrganizationAgent.member_access) == "all",
            and_(
                col(OrganizationAgent.member_access) == "selected",
                cast(col(OrganizationAgent.allowed_user_ids), JSONB).contains([actor]),
            ),
        ),
        select(col(Membership.user_id))
        .where(col(Membership.workspace_id) == ws, col(Membership.user_id) == actor)
        .exists(),
    )


def trial_permits(org: str, ws: str, actor: str) -> ColumnElement[bool]:
    binding = col(AgentDefinition.draft)
    local = aliased(AgentDefinition)
    restriction = aliased(AgentPolicy)
    active = (
        select(col(OrganizationAgent.id))
        .join(
            OrganizationMembership, col(OrganizationMembership.org_id) == OrganizationAgent.org_id
        )
        .join(Workspace, col(Workspace.org_id) == OrganizationAgent.org_id)
        .join(Membership, col(Membership.workspace_id) == Workspace.id)
        .where(
            col(OrganizationAgent.id) == binding["source"].as_string(),
            col(OrganizationAgent.org_id) == org,
            col(OrganizationAgent.enabled),
            col(OrganizationAgent.policy_revision) == binding["policy_revision"].as_integer(),
            or_(
                col(OrganizationAgent.member_access) == "all",
                and_(
                    col(OrganizationAgent.member_access) == "selected",
                    cast(col(OrganizationAgent.allowed_user_ids), JSONB).contains([actor]),
                ),
            ),
            col(OrganizationMembership.user_id) == actor,
            col(OrganizationMembership.created_at) <= col(AgentDefinition.created_at),
            col(OrganizationMembership.role).in_(["admin", "owner"]),
            col(Workspace.id) == ws,
            col(Workspace.archived_at).is_(None),
            col(Workspace.deletion_pending_at).is_(None),
            col(Membership.user_id) == actor,
            col(Membership.created_at) <= col(AgentDefinition.created_at),
        )
        .correlate(AgentDefinition)
        .exists()
    )
    # A workspace restriction on a previously distributed role still applies.
    denied = (
        select(col(local.id))
        .join(restriction, col(restriction.agent_id) == local.id)
        .where(
            col(local.org_id) == org,
            col(local.workspace_id) == ws,
            col(local.source_agent_id) == binding["source"].as_string(),
            or_(
                ~col(restriction.enabled),
                col(restriction.member_access) == "none",
                and_(
                    col(restriction.member_access) == "selected",
                    ~cast(col(restriction.allowed_user_ids), JSONB).contains([actor]),
                ),
            ),
        )
        .correlate(AgentDefinition)
        .exists()
    )
    return and_(active, ~denied)


def policy_permits(org: str, ws: str, actor: str) -> ColumnElement[bool]:
    users = col(AgentPolicy.allowed_user_ids)
    mode = col(AgentPolicy.member_access)
    source = (
        select(col(OrganizationAgent.id))
        .where(
            col(OrganizationAgent.id) == AgentDefinition.source_agent_id,
            source_permits(org, ws, actor),
        )
        .exists()
    )
    current = (
        select(col(AgentDefinition.id))
        .where(
            col(AgentDefinition.org_id) == org,
            col(AgentDefinition.workspace_id) == ws,
            col(AgentDefinition.id) == AgentPolicy.agent_id,
            or_(col(AgentDefinition.source_agent_id).is_(None), source),
            or_(~col(AgentDefinition.kind).startswith("trial"), trial_permits(org, ws, actor)),
        )
        .correlate(AgentPolicy)
        .exists()
    )
    return and_(
        col(AgentPolicy.org_id) == org,
        col(AgentPolicy.workspace_id) == ws,
        col(AgentPolicy.enabled),
        current,
        or_(
            mode == "all",
            and_(mode.is_(None), func.json_array_length(users) == 0),
            and_(or_(mode.is_(None), mode == "selected"), cast(users, JSONB).contains([actor])),
        ),
    )


def attempt_permits(org: str, ws: str, actor: str) -> ColumnElement[bool]:
    intent = col(ExecutionAttempt.intent)
    assistant = intent["superagent_id"].as_string()
    supervisor = and_(
        intent["role_kind"].as_string() == "supervisor",
        intent["profile_revision_id"].as_string() == intent["revision_id"].as_string(),
        assistant.is_not(None),
    )

    def authorized(key: ColumnElement[str] | Mapped[str]) -> ColumnElement[bool]:
        return (
            select(col(AgentPolicy.id))
            .where(col(AgentPolicy.agent_id) == key, policy_permits(org, ws, actor))
            .correlate(ExecutionAttempt)
            .exists()
        )

    # A synthesized answer and an original may expose their producers' content through
    # snapshots, history, SSE or the result endpoint. Apply the same live checks to all.
    producers = select(func.json_array_elements_text(intent["delivery"]["agents"])).correlate(
        ExecutionAttempt
    )
    allowed = select(col(AgentPolicy.agent_id)).where(policy_permits(org, ws, actor))
    sources_permitted = ~producers.except_(allowed).exists()

    # Only unbound historical records lack the server-issued role kind and profile.
    historical = and_(
        assistant.is_(None),
        intent["role_kind"].as_string().is_(None),
        col(ExecutionAttempt.agent_id) == "supervisor",
    )
    return or_(
        historical,
        and_(
            or_(assistant.is_(None), authorized(assistant)),
            or_(supervisor, authorized(col(ExecutionAttempt.agent_id))),
            or_(intent["delivery"].as_json().is_(None), sources_permitted),
        ),
    )
