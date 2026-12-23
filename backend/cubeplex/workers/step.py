"""One supervised CubeLoop session per durable delivery."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from functools import partial, wraps
from typing import Any, Literal

from cubeloop.agent.types import AgentEvent, HitlRequestEvent, MessageEndEvent, MessageUpdateEvent
from cubeloop.checkpointer.base import CheckpointData
from cubeloop.checkpointer.postgres import PostgresCheckpointer
from cubeloop.hitl import CheckpointedChannel, ask_user_tool
from cubeloop.hitl.types import HitlRequest
from cubeloop.providers.base import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCall,
    UserMessage,
)
from cubeloop.session.input import InputEnvelope
from cubeloop.session.session import ExecutionSession
from cubeloop.session.types import (
    ExecutionBoundary,
    ExecutionRequest,
    HostWait,
    PromptExecutionRequest,
    RespondExecutionRequest,
    ResumeExecutionRequest,
)
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.agents.graph import create_cubeplex_agent
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db.engine import async_session_maker
from cubeplex.llm.cache_markers import CubeplexCacheMarkerPolicy
from cubeplex.llm.resolver import resolve_task_preset
from cubeplex.middleware.execution_authority import ExecutionAuthorityMiddleware
from cubeplex.models import ConversationExecutionAdmission, SteeringMessage
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.prompts.system import BASE_SYSTEM_PROMPT
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.repositories.steering_message import SteeringMessageRepository
from cubeplex.services.conversation_execution import ResolvedExecution
from cubeplex.services.worker_approval import resume_answer
from cubeplex.services.worker_control import DISPATCH_WAKE, listen, notify_worker
from cubeplex.streams import worker_fragments
from cubeplex.streams.conversation_events import append_event
from cubeplex.streams.execution_adapter import execute_session, require_host_success
from cubeplex.workers.context import (
    InstanceCompaction,
    JobHistory,
    enqueue_summary,
    prepare_context,
    replay_message,
)
from cubeplex.workers.model import build_worker_model
from cubeplex.workers.role_tools import live_tools, role_inputs


class LeasedCheckpointer:
    """Hold the attempt row across each checkpoint operation, never across model calls."""

    def __init__(
        self,
        cp: PostgresCheckpointer,
        lease: ExecutionLease,
        backend: FernetBackend,
        *,
        restore: bool,
    ):
        self.backend = backend
        self.restore = restore
        self.cp = cp
        self.lease = lease

    async def guarded(
        self, operation: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any
    ) -> Any:
        async with async_session_maker.begin() as db:
            if not await ExecutionAttemptRepository(db).lock_owned(self.lease):
                raise RuntimeError("Lost execution lease before checkpoint")
            return await operation(*args, **kwargs)

    async def load(self, thread_id: str) -> CheckpointData | None:
        from cubeplex.services.tool_job_recovery import restore_pending_bindings

        async with async_session_maker.begin() as db:
            current = await ExecutionAttemptRepository(db).lock_owned(self.lease)
            if not current or (
                current.session_id != thread_id
                and thread_id not in current.intent.get("child_calls", {})
            ):
                raise RuntimeError("Lost execution lease before checkpoint")
            data = await self.cp.load(thread_id)
            if data and self.restore and current.session_id == thread_id:
                await restore_pending_bindings(db, current, data.messages, self.backend)
            return data

    async def append(self, thread_id: str, messages: list[Message]) -> None:
        saved = [replay_message(message) for message in messages]
        async with async_session_maker.begin() as db:
            current = await ExecutionAttemptRepository(db).lock_owned(self.lease)
            if not current:
                raise RuntimeError("Lost execution lease before checkpoint")
            for message in messages:
                if thread_id != current.session_id or not isinstance(message, AssistantMessage):
                    continue
                intent = dict(current.intent)
                intent.pop("pending_job_batch", None)
                calls = [c for c in message.content if isinstance(c, ToolCall)]
                if any(c.name == "start_tool_job" for c in calls):
                    # Approval can interrupt the batch before sibling jobs even exist.
                    batch = [current.run_id, message.id, [c.model_dump() for c in calls]]
                    cipher = await self.backend.encrypt(json.dumps(batch).encode())
                    intent["pending_job_batch"] = cipher.decode("ascii")
                current.intent = intent
            await self.cp.append(thread_id, saved)

    async def resume_host_wait(
        self,
        thread_id: str,
        run_id: str,
        wait_version: int,
        checkpoint_token: str,
        messages: list[Message],
    ) -> CheckpointData:
        async with async_session_maker.begin() as db:
            current = await ExecutionAttemptRepository(db).lock_owned(self.lease)
            if not current:
                raise RuntimeError("Lost execution lease before resume")
            child = current.intent.get("child_calls", {}).get(thread_id, {}).get("resume")
            ids = current.intent.get("resumed_inputs") if thread_id == current.session_id else None
            if child and not await self.cp.load_host_wait(thread_id, run_id):
                if not current.intent.get("resume_children") or thread_id != run_id:
                    raise PermissionError("Invalid child resume")
                ids = child["ids"]
            if not ids:
                return await self.cp.resume_host_wait(
                    thread_id, run_id, wait_version, checkpoint_token, messages
                )
            # Recovery already proved this exact resume committed. Return the
            # same durable batch to CubeLoop without consuming a second wait.
            data = await self.cp.load(thread_id)
            if (
                not data
                or not current.resume_pending
                or (child and len(data.messages) != child["boundary"] + len(ids))
                or (not child and (current.session_id != thread_id or current.run_id != run_id))
                or (child["version"] if child else current.wait_version) != wait_version
                or (child["token"] if child else current.checkpoint_token) != checkpoint_token
                or [m.metadata.get("input_id") for m in messages] != ids
                or [
                    m.metadata.get("input_id")
                    for m in data.messages[-len(ids) :]
                    if m.run_id == run_id and isinstance(m, UserMessage)
                ]
                != ids
                or await self.cp.load_host_wait(thread_id, run_id)
            ):
                raise PermissionError("Recovery checkpoint changed")
            return data

    def __getattr__(self, name: str) -> Any:
        operation = getattr(self.cp, name)
        return wraps(operation)(partial(self.guarded, operation))


def steering_input(row: SteeringMessage) -> InputEnvelope:
    return InputEnvelope(
        input_id=row.id,
        mode="steer",
        message=UserMessage(
            content=[TextContent(text=row.content)],
            metadata={"steer_id": row.client_steer_id},
        ),
    )


class WorkerInputs:
    def __init__(self, lease: ExecutionLease, attempt: ExecutionAttempt) -> None:
        self.lease = lease
        self.summary_queue: str | None = None
        self.owner = f"{attempt.id}:{lease.epoch}"
        self.run_id = attempt.run_id
        self.external_wait = False
        self.host_wait: HostWait | None = None
        self.session: ExecutionSession | None = None

    async def committed(self, input_id: str) -> None:
        async with async_session_maker.begin() as db:
            owner = await ExecutionAttemptRepository(db).lock_owned(self.lease)
            if not owner:
                return
            if input_id in owner.intent.get("child_calls", {}):
                from cubeplex.workers.child_jobs import update_call

                update_call(owner, input_id, delivered=True)
                return
            if input_id.startswith("tjev-"):
                from cubeplex.workers.job_inputs import acknowledge

                await acknowledge(db, self.lease, input_id)
                return
            repo = SteeringMessageRepository(
                db, org_id=self.lease.org_id, workspace_id=self.lease.workspace_id
            )
            await repo.mark_owned_injected(row_id=input_id, owner=self.owner)

    async def claim_steering(
        self, db: AsyncSession, attempt: ExecutionAttempt, actor: str
    ) -> list[SteeringMessage]:
        repo = SteeringMessageRepository(
            db, org_id=self.lease.org_id, workspace_id=self.lease.workspace_id
        )
        rows = await repo.claim_queued(run_id=self.run_id, owner=self.owner)
        if rows:
            admission = await db.get(ConversationExecutionAdmission, self.lease.admission_id)
            if not admission or any(
                row.source_kind != "user_message"
                or row.sender_user_id != actor
                or row.execution_generation != admission.execution_generation
                or row.conversation_id != attempt.conversation_id
                for row in rows
            ):
                raise PermissionError("Invalid Worker steering input")
        return rows

    async def drain(self, attempt: ExecutionAttempt, actor: str) -> bool:
        async with async_session_maker.begin() as db:
            if not await ExecutionAttemptRepository(db).renew(self.lease):
                return False
            if attempt.intent.get("a2a"):
                from cubeplex.services.agent_adapters.registry import require_inbound

                await require_inbound(
                    db, attempt.org_id, attempt.workspace_id, actor, attempt.agent_id
                )
            if not attempt.is_supervisor:
                await live_tools(db, attempt, actor)
            if self.session is None:
                return True
            repo = SteeringMessageRepository(
                db, org_id=self.lease.org_id, workspace_id=self.lease.workspace_id
            )
            for row in await repo.list_owned_cancel_requests(run_id=self.run_id, owner=self.owner):
                if self.session.cancel_input(row.id).status == "cancelled":
                    await repo.mark_owned_cancelled(row_id=row.id, owner=self.owner)
            for row in await self.claim_steering(db, attempt, actor):
                receipt = self.session.submit_input(steering_input(row))
                if receipt.status not in ("queued", "committed"):
                    await repo.return_claim_to_queue(row_id=row.id, owner=self.owner)
            return True


async def _prompt(
    inputs: WorkerInputs,
    lease: ExecutionLease,
    attempt: ExecutionAttempt,
    execution: ResolvedExecution,
    answer: dict[str, Any] | None,
    actor: str,
) -> HitlRequest | None:
    if attempt.intent.get("inbox_for") and (
        "external_operation" in attempt.intent or attempt.intent.get("a2a")
    ):
        raise PermissionError("Inbox deliveries cannot authorize adapter calls")
    if attempt.intent.get("a2a"):
        from cubeplex.services.agent_adapters.registry import require_inbound

        async with async_session_maker() as db:
            await require_inbound(db, attempt.org_id, attempt.workspace_id, actor, attempt.agent_id)
    if "external_operation" in attempt.intent:
        from cubeplex.services.agent_adapters.execution import dispatch

        if attempt.enforce_write_policy:
            from cubeplex.services.write_approval import external_question

            async with async_session_maker.begin() as db:
                pending = await external_question(db, lease, actor, answer)
                if pending:
                    return pending
        inputs.external_wait = await dispatch(lease, attempt, actor)
        return None
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with async_session_maker() as db:
        if attempt.intent.get("inbox_for"):
            from cubeplex.services.orchestration.wake import pending as pending_messages

            if not await pending_messages(db, attempt):
                raise PermissionError("Inbox delivery expired or revoked")
        from cubeplex.workers.context import turn_content
        from cubeplex.workers.model import load_snapshot_and_release

        content = await turn_content(db, attempt, actor)
        selected = attempt.intent.get("model")
        snap = await load_snapshot_and_release(db, attempt.org_id, backend, selected=selected)
        if selected and snap.model_presets[0].chain != execution.model_preset().chain:
            raise PermissionError("Pinned model changed")
    async with shared_checkpointer() as shared, AsyncExitStack() as stack:
        model = build_worker_model(
            snap,
            execution.model_preset(),
            meter=(attempt, actor, "llm_call"),
            selected=selected,
            stack=stack,
            cache_policy_factory=lambda slug: (
                CubeplexCacheMarkerPolicy()
                if snap.providers[slug].api == "anthropic-messages"
                else None
            ),
            reasoning=execution.reasoning,
        )
        cp = LeasedCheckpointer(
            shared, lease, backend, restore=bool(answer or attempt.intent.get("submission_repair"))
        )
        channel = CheckpointedChannel(
            checkpointer=cp,
            thread_id=attempt.session_id,
            run_id=attempt.run_id,
            default_timeout=None,
            allow_inside_custom_tool=attempt.enforce_write_policy
            or config.get("tool_jobs.enabled") is True
            or bool(attempt.intent.get("has_tool_jobs")),
        )
        from cubeplex.workers.child_jobs import ChildJobs

        ask = ask_user_tool(channel)
        children = ChildJobs(lease, inputs, actor, backend, cp, model, ask)
        prompt, tools, groups = await role_inputs(
            stack,
            lease,
            attempt,
            backend,
            ask,
            model.spec.context_window,
            channel,
            subagent=children.tool,
        )
        repairing = bool(attempt.intent.get("submission_repair"))
        await prepare_context(
            cp, attempt, actor, resume=bool(answer) or repairing or attempt.resume_pending
        )
        window = model.spec.context_window - (model.spec.max_tokens or 0)
        if window <= 0:
            window = model.spec.context_window or 128000
        compaction = InstanceCompaction(
            build_worker_model(
                snap,
                resolve_task_preset(snap, "compaction"),
                stack=stack,
                selected=selected,
                meter=(attempt, actor, "compaction"),
            ),
            window,
        )
        if attempt.task_id and attempt.is_supervisor:
            from cubeplex.workers.collaboration import (
                collaboration_tools,
                summary_groups,
                summary_tools,
            )

            tools.extend(collaboration_tools(lease, snap))
            if attempt.autonomous:
                tools = [
                    tool
                    for tool in tools
                    if tool.name
                    in {
                        "ask_user",
                        "list_agents",
                        "delegate_task",
                        "read_task_inbox",
                        "read_task_result",
                    }
                ]
                groups = []
            elif attempt.intent.get("inbox_for"):
                tools = summary_tools(tools)
                groups = summary_groups(groups)
        using_evidence = False

        async def require_authority(*, decision: bool = False) -> None:
            nonlocal using_evidence
            async with async_session_maker.begin() as db:
                current = await ExecutionAttemptRepository(db).lock_owned(lease, check_jobs=True)
                if not current:
                    await db.commit()
                    raise PermissionError("Worker authority revoked")
                if decision and current.resume_pending:
                    current.resume_pending = False
                    current.wait_kind = None
                    current.checkpoint_token = None
                    current.intent = {
                        k: v
                        for k, v in current.intent.items()
                        if k not in {"resumed_inputs", "resume_children"}
                    }
                if decision and "submission_repair" in current.intent:
                    current.intent = {
                        k: v for k, v in current.intent.items() if k != "submission_repair"
                    }
                using_evidence = bool(
                    current.intent.get("read_messages") or current.intent.get("has_tool_jobs")
                )
                if decision and current.autonomous:
                    from cubeplex.services.orchestration.limits import allow_decision

                    if not allow_decision(current):
                        await db.commit()
                        raise PermissionError("No progress after three decisions")
                if decision and current.intent.get("has_tool_jobs"):
                    from cubeplex.workers.job_inputs import record_decision

                    await record_decision(db, current)

        agent = create_cubeplex_agent(
            middleware=[
                ExecutionAuthorityMiddleware(
                    require_authority=require_authority,
                    before_decision=partial(require_authority, decision=True),
                ),
                JobHistory(),
                compaction,
            ],
            channel=channel,
            tools=tools,
            deferred_tool_groups=groups or None,
            bound_model=model,
            system_prompt=BASE_SYSTEM_PROMPT + ("\n\n" + prompt if prompt else ""),
            checkpointer=cp,
            thread_id=attempt.session_id,
            reasoning=execution.reasoning,
        )
        if any(tool.name == "read_tool_job" for tool in tools):
            from cubeplex.workers.job_inputs import boundary

            child_enabled = any(t.name == "subagent" for t in tools)

            async def parent_boundary(
                current: ExecutionBoundary,
            ) -> tuple[InputEnvelope, ...] | str | None:
                answers = await children.advance() if child_enabled else ()
                action = await boundary(current, lease=lease, actor=actor, backend=backend)
                if answers:
                    return answers + (action if isinstance(action, tuple) else ())
                return action

            agent.session.on_boundary = parent_boundary
        await agent.session.load_checkpoint()
        request: ExecutionRequest
        if attempt.resume_pending:
            from cubeplex.workers.job_inputs import pending_inputs

            if (
                attempt.wait_kind != "tool_jobs"
                or not attempt.wait_version
                or not attempt.checkpoint_token
                or not agent.session.on_boundary
            ):
                raise PermissionError("Invalid job wait")
            answers = (
                await children.advance()
                if attempt.intent.get("child_calls") and not attempt.intent.get("resumed_inputs")
                else ()
            )
            async with async_session_maker.begin() as db:
                owner = await ExecutionAttemptRepository(db).lock_owned(lease)
                if not owner:
                    raise PermissionError("Worker lease lost")
                if owner.intent.get("resumed_inputs"):
                    from cubeplex.workers.job_inputs import recovered_inputs

                    events = await recovered_inputs(db, owner, actor, backend)
                else:
                    rows = await inputs.claim_steering(db, owner, actor)
                    events = (
                        answers
                        + tuple(steering_input(row) for row in rows)
                        + await pending_inputs(db, owner, actor, backend)
                    )
                if not events and owner.intent.get("child_calls"):
                    inputs.host_wait = HostWait(
                        "tool_jobs",
                        attempt.wait_version,
                        attempt.checkpoint_token,
                        attempt.boundary_seq or 0,
                    )
                    return None
                if not events:
                    raise PermissionError("No authorized resume inputs")
            request = ResumeExecutionRequest(
                attempt.run_id, inputs.owner, attempt.wait_version, attempt.checkpoint_token, events
            )
        elif repairing:
            from cubeplex.services.tool_job_recovery import repair_receipts

            request = await repair_receipts(cp, attempt, tools)
        elif answer:
            pending = await cp.load_pending_request(attempt.session_id)
            if (
                not pending
                or pending.question_id != answer["question_id"]
                or (await cp.load_pending_run_id(attempt.session_id) != attempt.run_id)
            ):
                raise RuntimeError("Approval checkpoint changed")
            request = RespondExecutionRequest(
                run_id=attempt.run_id,
                attempt_id=attempt.id,
                question_id=pending.question_id,
                answer=answer["answers"],
            )
        else:
            request = PromptExecutionRequest(
                run_id=attempt.run_id,
                attempt_id=attempt.id,
                message=content,
            )
        async with asyncio.TaskGroup() as tasks:
            client = await stack.enter_async_context(worker_fragments.cache())
            streaming = not attempt.intent.get("autonomous")
            buffered: list[str] = []
            last_flush = 0.0

            async def on_event(event: AgentEvent) -> None:
                nonlocal streaming, last_flush
                if (
                    streaming
                    and isinstance(event, MessageUpdateEvent)
                    and event.stream_event.type == "text_delta"
                    and event.stream_event.delta
                ):
                    if using_evidence:
                        buffered.append(event.stream_event.delta)
                    else:
                        streaming = await worker_fragments.publish(
                            client, attempt.id, event.stream_event.delta
                        )

                # Only evidence-dependent output needs a transaction. Send the first
                # fragment immediately, then coalesce tokens until the next check.
                if buffered and (
                    isinstance(event, MessageEndEvent) or time.monotonic() - last_flush >= 0.1
                ):
                    async with async_session_maker.begin() as db:
                        if not await ExecutionAttemptRepository(db).lock_owned(
                            lease, check_jobs=True
                        ):
                            await db.commit()
                            raise PermissionError("Evidence access revoked")
                        streaming = await worker_fragments.publish(
                            client, attempt.id, "".join(buffered)
                        )
                    buffered.clear()
                    last_flush = time.monotonic()

                if (
                    isinstance(event, MessageUpdateEvent)
                    and event.stream_event.type == "text_delta"
                    and (event.stream_event.delta or "").strip()
                    and compaction.started is not None
                ):
                    logger.info(
                        "worker_model attempt={} first_text_ms={}",
                        attempt.id,
                        int((time.monotonic() - compaction.started) * 1000),
                    )
                    compaction.started = None
                if isinstance(event, MessageEndEvent) and isinstance(
                    event.message, AssistantMessage
                ):
                    usage = event.message.usage
                    if usage:
                        logger.info(
                            "worker_usage attempt={} input={} cache_read={} cache_write={}",
                            attempt.id,
                            usage.input_tokens,
                            usage.cache_read_tokens,
                            usage.cache_write_tokens,
                        )
                if isinstance(event, HitlRequestEvent):
                    tasks.create_task(agent.detach())

            inputs.session = agent.session
            result = await execute_session(
                on_checkpoint_input=inputs.committed,
                session=agent.session,
                request=request,
                on_agent_event=on_event,
            )
        if result.host_wait and result.host_wait.kind == "tool_jobs":
            if result.outcome != "suspended" or not result.checkpoint_committed:
                raise RuntimeError("Incomplete tool job checkpoint")
            inputs.host_wait = result.host_wait
            return None
        require_host_success(result)
        inputs.summary_queue = compaction.queue
        return result.pending_request


async def execute_step(lease: ExecutionLease) -> None:
    async with async_session_maker.begin() as db:
        repo = ExecutionAttemptRepository(db)
        attempt = await repo.lock_owned(lease, check_jobs=True)
        if not attempt:
            await repo.finish_stopped(lease)
            return
        answer = await resume_answer(db, attempt)
        resuming = attempt.resume_pending or bool(attempt.intent.get("submission_repair"))
        if "external_operation" in attempt.intent:
            from cubeplex.services.agent_adapters.execution import operation

            op = await operation(db, lease, attempt.intent["external_operation"])
            resuming = (op.delivery or {}).get("resume_epoch") == lease.epoch
        if not answer and not resuming and not await repo.start(lease):
            await repo.finish_stopped(lease)
            return
        admission = await db.get(ConversationExecutionAdmission, lease.admission_id)
        assert attempt and admission
        execution = ResolvedExecution.model_validate(admission.resolved_execution)
    summary_queue = None
    pending = None
    status: Literal["completed", "failed", "waiting"] = "failed"
    try:
        async with asyncio.TaskGroup() as tasks:
            inputs = WorkerInputs(lease, attempt)
            wakeup = asyncio.Event()
            watcher = tasks.create_task(listen(attempt.run_id, wakeup))
            task = tasks.create_task(
                _prompt(inputs, lease, attempt, execution, answer, admission.actor_user_id)
            )
            task.add_done_callback(lambda _: wakeup.set())
            while not task.done():
                try:
                    await asyncio.wait_for(wakeup.wait(), timeout=1)
                except TimeoutError:
                    pass
                wakeup.clear()
                if not task.done() and not await inputs.drain(attempt, admission.actor_user_id):
                    task.cancel()
                    break
            watcher.cancel()
        if not task.cancelled():
            pending = task.result()
            status = (
                "waiting" if pending or inputs.external_wait or inputs.host_wait else "completed"
            )
    except Exception:
        logger.exception("Execution failed for attempt {}", lease.attempt_id)
    async with async_session_maker.begin() as db:
        repo = ExecutionAttemptRepository(db)
        if not await repo.finish(
            lease, status, host_wait=inputs.host_wait if status == "waiting" else None
        ):
            await repo.finish_stopped(lease)
        elif status == "waiting" and not pending:
            if inputs.host_wait:
                current = await db.get(ExecutionAttempt, attempt.id)
                if current and current.resume_pending:
                    await db.commit()
                    await notify_worker(DISPATCH_WAKE)
            return
        elif not pending:
            if status == "completed":
                summary_queue = inputs.summary_queue
            elif "external_operation" in attempt.intent and attempt.enforce_write_policy:
                op = await operation(db, lease, attempt.intent["external_operation"])
                if op.state == "pending":
                    op.state = "denied"
            await SteeringMessageRepository(
                db, org_id=lease.org_id, workspace_id=lease.workspace_id
            ).finalize_active_for_run(attempt.run_id)
        else:
            if pending.question_id.startswith("write-") or (
                pending.payload.kind == "ask"
                and len(pending.payload.questions) == 1
                and pending.payload.questions[0].key.startswith("write-")
            ):
                from datetime import UTC, datetime, timedelta

                current = await db.get(ExecutionAttempt, attempt.id)
                assert current
                now = datetime.now(UTC)
                remaining = (current.deadline - now).total_seconds()
                if current.intent.get("autonomous"):
                    from cubeplex.services.orchestration import limits

                    remaining = limits.ATTEMPT_SECONDS - limits.elapsed(
                        limits.intervals(current, now), "running"
                    )
                current.intent = {**current.intent, "approval_remaining": remaining}
                current.deadline = now + timedelta(hours=24)
            await append_event(
                db,
                attempt.conversation_id,
                event_type="approval_requested",
                actor_user_id=admission.actor_user_id,
                attempt_id=attempt.id,
                session_id=attempt.session_id,
                run_id=attempt.run_id,
                instance_id=attempt.instance_id,
                task_id=attempt.task_id,
                data={
                    "approval_id": f"{attempt.id}.{lease.epoch}",
                    "question_id": pending.question_id,
                    "version": lease.epoch,
                    "payload": pending.payload.model_dump(mode="json"),
                },
            )
    if summary_queue:
        await enqueue_summary(attempt.id, summary_queue)
