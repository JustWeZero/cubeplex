"""An isolated installation on the last pre-dispatch schema can expand without a reset."""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.models import (
    AgentTask,
    Conversation,
    ConversationExecutionAdmission,
    Credential,
    ExecutionAttempt,
    ExternalOperation,
    Membership,
    Model,
    Organization,
    Provider,
    User,
    Workspace,
)
from cubeplex.models.agent_role import AgentDefinition
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.models.external_connection import WorkspaceConnection
from cubeplex.services.worker_approval import pending_request
from tests.e2e.test_background_task_migration import _migrate
from tests.e2e.test_background_task_migration import isolated_lifecycle_db as isolated_lifecycle_db


async def test_expand_preserves_waiting_and_uncertain_work(
    isolated_lifecycle_db: AsyncSession,
) -> None:
    db = isolated_lifecycle_db
    await asyncio.to_thread(_migrate, "b559f1f2ce00")
    org = Organization(name="Legacy", slug="legacy")
    user = User(email="legacy@example.invalid", hashed_password="test")
    db.add_all([org, user])
    await db.flush()
    ws = Workspace(org_id=org.id, name="Original")
    secret = Credential(
        org_id=org.id, name="connection", kind="external", value_encrypted=b"fixture"
    )
    provider = Provider(
        org_id=org.id, name="Legacy", slug="legacy", base_url="https://example.invalid"
    )
    db.add_all([ws, secret, provider])
    await db.flush()
    scope = {"org_id": org.id, "workspace_id": ws.id}
    await db.execute(
        text("""
        INSERT INTO agent_definitions (id, org_id, workspace_id, kind, draft, created_at, updated_at)
        VALUES ('agt_legacy', :org_id, :workspace_id, 'supervisor', '{"name":"Legacy"}', now(), now())
    """),
        scope,
    )
    conv = Conversation(
        **scope, creator_user_id=user.id, title="Old", multi_agent=True, superagent_id="agt_legacy"
    )
    db.add_all(
        [
            conv,
            Membership(user_id=user.id, workspace_id=ws.id, role="member"),
            WorkspaceConnection(**scope, credential_id=secret.id, settings={"name": "legacy"}),
            Model(
                org_id=org.id,
                provider_id=provider.id,
                model_id="m",
                display_name="Original",
                context_window=8192,
                max_tokens=512,
            ),
        ]
    )
    await db.flush()
    deadline = datetime.now(UTC) + timedelta(minutes=7)
    question = {"question_id": "keep", "version": 4}
    for state, status in (("pending", "waiting"), ("unknown", "reconciling")):
        admission = ConversationExecutionAdmission(
            **scope,
            conversation_id=conv.id,
            actor_user_id=user.id,
            source_kind="user_message",
            source_id=state,
            execution_generation=0,
            run_id=state,
        )
        db.add(admission)
        await db.flush()
        task_id = "tsk_" + state
        attempt = ExecutionAttempt(
            **scope,
            conversation_id=conv.id,
            admission_id=admission.id,
            run_id=state,
            task_id=task_id,
            session_id=state,
            instance_id=state,
            agent_id="supervisor",
            status=status,
            intent={"external_operation": state, "approval_remaining": 42},
            lease_epoch=4,
            deadline=deadline,
        )
        db.add(attempt)
        await db.flush()
        db.add(
            AgentTask(
                **scope,
                id=task_id,
                root_task_id=task_id,
                actor_user_id=user.id,
                conversation_id=conv.id,
                attempt_id=attempt.id,
            )
        )
        await db.flush()
        db.add(
            ExternalOperation(
                **scope,
                id=state,
                attempt_id=attempt.id,
                task_id=task_id,
                target="legacy",
                binding_hash="pinned",
                state=state,
                remote_user=user.id,
                remote_id="receipt" if state == "unknown" else None,
            )
        )
        if status == "waiting":
            db.add(
                ConversationEvent(
                    **scope,
                    conversation_id=conv.id,
                    durable_seq=1,
                    attempt_id=attempt.id,
                    event_type="approval_requested",
                    data=question,
                )
            )
            waiting = attempt.id
    await db.commit()

    async def snapshot() -> list[object]:
        return [
            await db.scalar(
                text(f"SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM {table} t")
            )
            for table in (
                "organizations",
                "memberships",
                "models",
                "providers",
                "credentials",
                "workspace_connections",
                "conversations",
                "execution_attempts",
                "conversation_events",
                "external_operations",
            )
        ]

    before = await snapshot()
    await db.commit()
    await asyncio.to_thread(_migrate, "head")
    assert await snapshot() == before
    db.expire_all()
    agent = await db.get(AgentDefinition, "agt_legacy")
    assert agent and agent.draft_version == 1 and agent.draft == {"name": "Legacy"}
    row = await db.get(ExecutionAttempt, waiting)
    assert row and not row.autonomous and row.deadline == deadline
    assert await pending_request(db, row) == question
