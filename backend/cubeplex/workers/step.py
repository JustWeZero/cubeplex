"""One supervised CubeLoop session per durable delivery."""

import asyncio
from typing import Literal

from cubeloop.session.types import PromptExecutionRequest
from loguru import logger

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.agents.graph import create_cubeplex_agent
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db.engine import async_session_maker
from cubeplex.llm.builder import build_chain_model
from cubeplex.llm.cache_markers import CubeplexCacheMarkerPolicy
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.models import ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.prompts.system import BASE_SYSTEM_PROMPT
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.services.conversation_execution import ResolvedExecution
from cubeplex.streams.execution_adapter import require_host_success


async def _prompt(attempt: ExecutionAttempt, execution: ResolvedExecution) -> None:
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with async_session_maker() as db:
        snap = await load_llm_snapshot(db, attempt.org_id, backend)
    model = build_chain_model(
        snap,
        execution.model_preset(),
        cache_policy_factory=lambda slug: (
            CubeplexCacheMarkerPolicy()
            if snap.providers[slug].api == "anthropic-messages"
            else None
        ),
        reasoning=execution.reasoning,
    )
    async with shared_checkpointer() as cp:
        agent = create_cubeplex_agent(
            bound_model=model,
            system_prompt=BASE_SYSTEM_PROMPT,
            checkpointer=cp,
            thread_id=attempt.session_id,
            reasoning=execution.reasoning,
        )
        await agent.session.load_checkpoint()
        result = await agent.session.execute(
            PromptExecutionRequest(
                run_id=attempt.run_id,
                attempt_id=attempt.id,
                message=attempt.intent["content"],
            )
        )
        require_host_success(result)


async def execute_step(lease: ExecutionLease) -> None:
    async with async_session_maker.begin() as db:
        repo = ExecutionAttemptRepository(db)
        if not await repo.start(lease):
            return
        attempt = await db.get(ExecutionAttempt, lease.attempt_id)
        admission = await db.get(ConversationExecutionAdmission, lease.admission_id)
        assert attempt and admission
        execution = ResolvedExecution.model_validate(admission.resolved_execution)
    status: Literal["completed", "failed"] = "failed"
    try:
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(_prompt(attempt, execution))
            while not task.done():
                if (await asyncio.wait({task}, timeout=15))[0]:
                    break
                async with async_session_maker.begin() as db:
                    if not await ExecutionAttemptRepository(db).renew(lease):
                        task.cancel()
                        return
        status = "completed"
    except Exception:
        logger.exception("Execution failed for attempt {}", lease.attempt_id)
    async with async_session_maker.begin() as db:
        await ExecutionAttemptRepository(db).finish(lease, status)
