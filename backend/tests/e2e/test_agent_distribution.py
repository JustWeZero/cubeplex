import asyncio

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models import Conversation, Membership, Workspace
from cubeplex.repositories.agent_role import InstanceRepository
from cubeplex.services.agent_binding import bind_instance
from cubeplex.services.agent_distribution import AgentDistribution, OrganizationAgents
from cubeplex.services.conversation_execution import MessageRoute

Client = tuple[httpx.AsyncClient, str, str]
Factory = async_sessionmaker[AsyncSession]
DRAFT = {"name": "Writer", "description": "write", "system_prompt": "private", "model_id": "pro"}


@pytest.mark.asyncio
async def test_shared_version_distinct_executions(
    four_layer_admin_and_member: tuple[Client, Client], session_factory: Factory
) -> None:
    (admin, ws, owner), (member, _, actor) = four_layer_admin_and_member
    async with session_factory.begin() as db:
        first = await db.get(Workspace, ws)
        assert first
        org = first.org_id
        sources = OrganizationAgents(db, org, owner)
        source = await sources.create("native", DRAFT)
        revision = await sources.publish(source.id, "v1", {**DRAFT, "chain": ["pro"]})
        await sources.distribute(source.id, "all", [])
        future = Workspace(org_id=org, name="Future")
        db.add(future)
        await db.flush()
        db.add(Membership(workspace_id=future.id, user_id=actor, role="member"))
        db.add(Membership(workspace_id=future.id, user_id=owner, role="admin"))

    async def use(workspace: str) -> tuple[str, str, str]:
        async with session_factory.begin() as db:
            role = await AgentDistribution(db, org, workspace).resolve(source.id, actor)
            assert role
            conversation = Conversation(
                org_id=org, workspace_id=workspace, creator_user_id=actor, title="private"
            )
            db.add(conversation)
            await db.flush()
            binding = await bind_instance(
                InstanceRepository(db, org_id=org, workspace_id=workspace),
                conversation.id,
                actor,
                MessageRoute(agent_id=role.id),
            )
            assert binding.revision and binding.revision.source_revision_id == revision.id
            return role.id, binding.revision.id, binding.instance.id

    one, concurrent = await asyncio.gather(use(ws), use(ws))
    assert one[:2] == concurrent[:2]
    other = await use(future.id)
    assert all(a != b for a, b in zip(one, other, strict=True))
    response = await member.get(f"/api/v1/ws/{ws}/agents/{one[0]}")
    assert response.json()["name"] == "Writer"
    assert "private" not in response.text
    path = f"/api/v1/ws/{ws}/agents/{one[0]}"
    assert "private" not in (await admin.get(path)).text
    assert (await admin.put(path + "/draft", json=DRAFT)).status_code == 404

    from cubeplex.repositories.agent_role import RoleRepository

    async with session_factory.begin() as db:
        await OrganizationAgents(db, org, owner).distribute(source.id, "selected", [future.id])
    assert (await member.get(f"/api/v1/ws/{ws}/agents/{one[0]}")).status_code == 404
    async with session_factory.begin() as db:
        roles = RoleRepository(db, org_id=org, workspace_id=ws)
        assert not (await roles.policy(one[0])).permits(actor)
        assert not await roles.published(actor, "", 10)
        assert await AgentDistribution(db, org, future.id).resolve(source.id, actor)

    from cubeplex.models import AgentInstance, OrganizationAgentRevision

    deleted = await admin.delete(f"/api/v1/workspaces/{ws}")
    assert deleted.json()["deleted"], deleted.text
    async with session_factory.begin() as db:
        assert await db.get(Workspace, ws) is None
        assert await db.get(OrganizationAgentRevision, revision.id)
        assert await db.get(AgentInstance, other[2])
        surviving = await AgentDistribution(db, org, future.id).resolve(source.id, actor)
        assert surviving and surviving.id == other[0]


@pytest.mark.asyncio
async def test_restrictions_and_copy(session_factory: Factory) -> None:
    from secrets import token_hex

    from cubeplex.models import Organization, OrganizationMembership, User
    from cubeplex.repositories.agent_role import RoleRepository

    async with session_factory() as db:
        org = Organization(name="A", slug=token_hex(8))
        other = Organization(name="B", slug=token_hex(8))
        user = User(email=f"{token_hex(8)}@test.invalid", hashed_password="!")
        db.add_all([org, other, user])
        await db.flush()
        ws = Workspace(org_id=org.id, name="A")
        foreign = Workspace(org_id=other.id, name="B")
        db.add_all([ws, foreign])
        await db.flush()
        for space in [ws, foreign]:
            db.add(OrganizationMembership(org_id=space.org_id, user_id=user.id, role="owner"))
            db.add(Membership(workspace_id=space.id, user_id=user.id, role="admin"))
        await db.flush()
        publisher = OrganizationAgents(db, org.id, user.id)
        source = await publisher.create("native", DRAFT)
        await publisher.publish(
            source.id, "one", {**DRAFT, "credentials": ["hidden"], "chain": ["pro"]}
        )
        with pytest.raises(LookupError):
            await publisher.distribute(source.id, "selected", [foreign.id])
        await publisher.distribute(source.id, "all", [])
        assert not await AgentDistribution(db, other.id, foreign.id).resolve(source.id, user.id)
        assert not await AgentDistribution(db, org.id, foreign.id).resolve(source.id, user.id)
        roles = RoleRepository(db, org_id=org.id, workspace_id=ws.id)
        catalog = await roles.published(user.id, "", 10)
        assert len(catalog) == 1
        local_id = catalog[0]["agent_id"]
        manager = AgentDistribution(db, org.id, ws.id)
        copy = await manager.copy_private(source.id, user.id)
        assert copy.id != local_id and not copy.source_agent_id and not copy.active_revision_id
        assert copy.draft == DRAFT
        await manager.restrict(source.id, user.id, enabled=True, access="selected", user_ids=[])
        await publisher.publish(source.id, "two", {**DRAFT, "name": "Updated"})
        assert not await manager.resolve(source.id, user.id)
        assert not await roles.published(user.id, "", 10)
        await manager.restrict(source.id, user.id, enabled=True, access="all", user_ids=[])
        role = await manager.resolve(source.id, user.id)
        assert role and role.id == local_id
        assert (await roles.revisions(local_id))[0].version == 2
        assert copy.draft == DRAFT
        await publisher.set_access(source.id, enabled=True, access="selected", user_ids=[user.id])
        assert (await roles.policy(local_id)).permits(user.id)
        await publisher.set_access(source.id, enabled=True, access="none", user_ids=[])
        assert not (await roles.policy(local_id)).permits(user.id)
        assert not await manager.resolve(source.id, user.id)
