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
