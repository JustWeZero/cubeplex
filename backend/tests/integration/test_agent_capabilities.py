from typing import Any

import pytest
from cubeloop.agent.types import AgentTool
from cubeloop.deferred import DeferredToolGroup

from cubeplex.tools.registry import list_builtin_tools
from cubeplex.workers.role_tools import restrict_group


@pytest.mark.asyncio
async def test_deferred_and_eager_expansion_enforce_the_same_revocation() -> None:
    original = list_builtin_tools()
    name = original[0].name
    live = {name}

    async def load() -> list[AgentTool[Any]]:
        return original

    async def check(tool_name: str) -> None:
        if tool_name not in live:
            raise PermissionError

    group = DeferredToolGroup(
        group_id="group",
        display_name="tools",
        description="",
        tool_names=[t.name for t in original],
        loader=load,
    )
    restricted = restrict_group(group, {name}, check)
    assert restricted.tool_names == [name]
    eager = await restricted.loader()
    assert [t.name for t in eager] == [name]
    live.clear()
    with pytest.raises(PermissionError):
        await eager[0].execute("id", {})
    with pytest.raises(PermissionError):
        await restricted.loader()


@pytest.mark.asyncio
async def test_summary_cannot_expand_or_execute_tools_but_keeps_their_public_schema() -> None:
    from cubeplex.workers.collaboration import summary_groups, summary_tools

    async def load() -> list[AgentTool[Any]]:
        pytest.fail("An automatic summary must not resolve connector credentials")

    group = DeferredToolGroup(
        group_id="g", display_name="connector", description="", tool_names=["write"], loader=load
    )
    (restricted,) = summary_groups([group])
    assert restricted.tool_names == ["write"]
    assert not await restricted.loader()
    original = list_builtin_tools()
    safe = summary_tools(original)
    for before, after in zip(original, safe, strict=True):
        assert after.name == before.name
        assert after.parameters.model_json_schema() == before.parameters.model_json_schema()
        assert (await after.execute("summary", {})).is_error
