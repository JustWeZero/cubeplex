"""Upgrade a historical schema in an isolated database and resume without regranting."""

import asyncio

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import select

from cubeplex.cli.agent_upgrade import inventory, migrate_space, provision
from cubeplex.llm.direct import DirectModel
from cubeplex.models import Conversation, Membership, User, Workspace
from cubeplex.models.agent_config import AgentConfig
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy, AgentRevision
from cubeplex.models.agent_task import AgentTask
from cubeplex.models.external_operation import ExternalOperation
from tests.e2e.test_initial_setup import installation as installation
from tests.e2e.test_initial_setup import migrate
from tests.e2e.test_superagents import Pair
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model


async def test_legacy_public(installation: tuple[httpx.AsyncClient, AsyncSession]) -> None:
    _, db = installation
    owner = User(email="owner@example.com", hashed_password="unused")
    user = User(email="user@example.com", hashed_password="unused")
    db.add_all([owner, user])
    await db.flush()
    for account, role in [(owner, "owner"), (user, "member")]:
        await db.execute(
            text(
                "INSERT INTO organization_memberships (org_id,user_id,role,created_at,updated_at) "
                "VALUES ('default-org',:uid,:role,now(),now())"
            ),
            {"uid": account.id, "role": role},
        )
    admin, member = owner.id, user.id
    org = "default-org"
    await db.commit()
    before = await inventory(db, org)
    assert before["members"] == 2
    await db.rollback()
    await asyncio.to_thread(migrate, "head")
    with pytest.raises(ValueError):
        await provision(db, org, member)
    await db.rollback()
    public = await provision(db, org, admin)
    await db.commit()
    assert public != "default-ws"
    assert await provision(db, org, admin) == public
    assert (await inventory(db, org))["members"] == 2
    assert await db.get(Membership, (member, "default-ws")) is None
    assert (await db.get(Membership, (member, public))).role == "member"
    assert (await db.get(Membership, (admin, public))).role == "admin"


async def test_resume(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, actor), (member, _, _) = four_layer_admin_and_member
    async with session_factory.begin() as db:
        space = await db.get(Workspace, ws)
        assert space
        org = space.org_id
        cfg = await db.scalar(select(AgentConfig).where(AgentConfig.workspace_id == ws))
        if not cfg:
            cfg = AgentConfig(org_id=org, workspace_id=ws)
            db.add(cfg)
        cfg.system_prompt = "Original workspace persona"
        worker = AgentDefinition(org_id=org, workspace_id=ws, draft={})
        db.add(worker)
        await db.flush()
        worker_id = worker.id
        old = AgentRevision(
            org_id=org,
            workspace_id=ws,
            agent_id=worker_id,
            version=1,
            name="Private",
            notes="",
            snapshot={"name": "Private"},
        )
        worker.active_revision_id = old.id
        db.add_all(
            [
                old,
                AgentPolicy(
                    org_id=org, workspace_id=ws, agent_id=worker_id, allowed_user_ids=[actor]
                ),
            ]
        )
        for multi in (False, True, True):
            db.add(
                Conversation(
                    org_id=org,
                    workspace_id=ws,
                    title="history",
                    creator_user_id=actor,
                    multi_agent=multi,
                    event_cursor=79,
                )
            )
        await db.flush()
        history_id = await db.scalar(
            select(Conversation.id)
            .where(Conversation.workspace_id == ws, Conversation.multi_agent)
            .limit(1)
        )
        task = AgentTask(
            org_id=org,
            workspace_id=ws,
            conversation_id=history_id,
            actor_user_id=actor,
            attempt_id=worker_id,
            root_task_id=worker_id,
            goal_revision=7,
            result="Original result",
        )
        task_id = task.id
        db.add(task)
        await db.flush()
        op = ExternalOperation(
            org_id=org,
            workspace_id=ws,
            task_id=task_id,
            attempt_id=worker_id,
            target="legacy",
            binding_hash="old",
            remote_user=actor,
            remote_id="remote-7",
            state="unknown",
            output="private",
        )
        db.add(op)
        await db.flush()
        review = (await inventory(db, org))["review"]
        assert review == [
            [ws, op.id, "unknown", task_id, worker_id, history_id, 79, "remote-7", "old"]
        ]
    async with session_factory() as db:
        with pytest.raises(ValueError):
            await migrate_space(db, org, ws, actor, None, 1)
        await db.rollback()
        choice = DirectModel.model_validate(model)
        for count in (1, 1, 0):
            assert await migrate_space(db, org, ws, actor, choice, 1) == count
            await db.commit()
        space = await db.get(Workspace, ws)
        assert space and space.default_superagent_id
        role = await db.get(AgentDefinition, space.default_superagent_id)
        assert role and role.active_revision_id and not role.source_agent_id
        revision = await db.get(AgentRevision, role.active_revision_id)
        assert revision and revision.snapshot["model_id"] == model["model_id"]
        assert revision.snapshot["system_prompt"] == "Original workspace persona"
        assert (await inventory(db, org))["review"] == review
        task_row = await db.get(AgentTask, task_id)
        assert task_row and task_row.goal_revision == 7 and task_row.result == "Original result"
        path = f"/api/v1/ws/{ws}/superagents/{role.id}/workers"
        assert [w["id"] for w in (await admin.get(path)).json()] == [worker_id]
        assert (await member.get(path)).json() == []

        rows = (await db.scalars(select(Conversation).where(Conversation.workspace_id == ws))).all()
        assert len(rows) == 3
        for row in rows:
            assert row.event_cursor == 79
            assert row.superagent_id == (role.id if row.multi_agent else None)
