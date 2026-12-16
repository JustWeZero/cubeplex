"""Bind a lazy, private sandbox to an authorized execution instance."""

from contextlib import AsyncExitStack
from functools import partial
from typing import Any

from cubeloop.agent.types import AgentTool

from cubeplex.agents.actions.capabilities.conversation_history import authorized_instance
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db.engine import async_session_maker
from cubeplex.middleware.sandbox import SandboxMiddleware
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.sandbox.lazy import LazySandbox
from cubeplex.sandbox.manager import SandboxManager
from cubeplex.sandbox.scope import resolve_sandbox_target_pure


async def instance_tools(
    stack: AsyncExitStack, attempt: ExecutionAttempt, user_id: str, backend: EncryptionBackend
) -> list[AgentTool[Any]]:
    async with async_session_maker() as db:
        instance = await authorized_instance(db, attempt, user_id)
    manager = SandboxManager(async_session_maker, backend)
    target, provider, workdir = await manager.resolve_run_sandbox_runtime(
        org_id=attempt.org_id,
        workspace_id=attempt.workspace_id,
        resolve_target=lambda mode: resolve_sandbox_target_pure(
            workspace_id=attempt.workspace_id,
            workspace_sandbox_mode=mode,
            caller_user_id=user_id,
            instance_id=instance.id,
        ),
    )
    sandbox = LazySandbox(
        manager=manager,
        scope_type=target.scope_type,
        scope_id=target.scope_id,
        user_id=target.owner_user_id,
        org_id=attempt.org_id,
        workspace_id=attempt.workspace_id,
        provider=provider,
        workdir=workdir,
    )
    stack.push_async_callback(sandbox.close)
    return SandboxMiddleware.instance_tools(
        sandbox, partial(manager.resolve_command_rules, attempt.org_id)
    )
