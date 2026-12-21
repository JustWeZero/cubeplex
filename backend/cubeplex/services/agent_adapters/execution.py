"""Worker-only dispatch. Never replay a possibly transmitted request."""

import asyncio
import json
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.auth.dependencies import request_context
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db.engine import async_session_maker
from cubeplex.models import (
    AgentTask,
    ConversationExecutionAdmission,
    ExecutionAttempt,
    ExternalOperation,
    User,
)
from cubeplex.objectstore import get_objectstore_client
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.services.credential import CredentialService
from cubeplex.services.orchestration.file_content import LIMIT, validate
from cubeplex.services.orchestration.files import authorized_version, record_transfer
from cubeplex.services.orchestration.tasks import TaskScope
from cubeplex.streams import worker_fragments
from cubeplex.streams.conversation_events import append_event
from cubeplex.utils.time import utc_isoformat

from . import a2a, cancel, dify, dify_files, hermes, probe
from .network import apply_auth, connection_client
from .registry import Binding, Operations, fingerprint, resolve_operation
from .wire import Rejected, Run, document

VERIFICATION_WINDOW = timedelta(minutes=5)


async def operation(db: AsyncSession, lease: ExecutionLease, key: str) -> ExternalOperation:
    op = await Operations(db, org_id=lease.org_id, workspace_id=lease.workspace_id).get(key)
    if not op or op.attempt_id != lease.attempt_id:
        raise PermissionError
    return op


class TargetChanged(PermissionError):
    pass


async def stop_requested(db: AsyncSession, lease: ExecutionLease) -> bool:
    admission = await db.get(ConversationExecutionAdmission, lease.admission_id)
    return bool(
        admission
        and admission.run_start_token == lease.attempt_id
        and admission.run_stop_requested_at
    )


async def authorize(
    db: AsyncSession,
    lease: ExecutionLease,
    op: ExternalOperation,
    actor: str,
    *,
    stopping: bool = False,
) -> tuple[TaskScope, AgentTask, Binding]:
    attempt = (
        await db.get(ExecutionAttempt, lease.attempt_id)
        if stopping
        else await ExecutionAttemptRepository(db).lock_owned(lease)
    )
    user = await db.get(User, actor)
    if not attempt or not user or not user.is_active:
        raise PermissionError
    scope = TaskScope(db, await request_context(lease.workspace_id, user, db))
    task, current = await scope.load(op.task_id)
    binding = await resolve_operation(db, current, actor, op.target)
    if stopping and (
        current.lease_epoch != lease.epoch
        or current.status != "running"
        or not current.lease_until
        or current.lease_until <= datetime.now(UTC)
        or op.state != "unknown"
    ):
        raise PermissionError
    if current.id != attempt.id or (task.cancelled and not stopping):
        raise PermissionError
    if (
        stopping
        and not task.cancelled
        and not (binding.kind == "agent" and await stop_requested(db, lease))
    ):
        raise PermissionError
    if binding.digest() != op.binding_hash:
        if op.state == "pending" and op.delivery:
            raise TargetChanged
        raise PermissionError
    return scope, task, binding


async def audit(
    scope: TaskScope, op: ExternalOperation, outcome: Literal["unknown", "success", "failed"]
) -> None:
    if op.file_id and op.version:
        await record_transfer(
            scope,
            op.task_id,
            file_id=op.file_id,
            version=op.version,
            recipient_id=op.target,
            operation_id=op.id,
            outcome=outcome,
        )


async def authenticate(
    db: AsyncSession, request: httpx.Request, item: Binding, actor: str, org_id: str
) -> None:
    if item.credential_id:
        service = CredentialService(
            CredentialRepository(db, org_id=org_id),
            FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
            org_id=org_id,
            actor_user_id=actor,
        )
        token = await service.get_decrypted(
            credential_id=item.credential_id, requesting_kind="agent_adapter"
        )
        apply_auth(request, item.kind, token)


async def workflow_sources(
    scope: TaskScope,
    task: AgentTask,
    attempt: ExecutionAttempt,
    op: ExternalOperation,
    run: Run,
    *,
    agent: bool = False,
) -> dict[str, Any]:
    from cubeplex.services.orchestration.plan import step_inputs

    step = attempt.intent.get("supervisor_step")
    selections = {}
    inherited: set[str] = set()
    if step:
        if not task.parent_task_id:
            raise PermissionError
        parent, source = await scope.load(task.parent_task_id)
        if (
            parent.cancelled
            or parent.root_task_id != task.root_task_id
            or parent.goal_revision != step["revision"]
        ):
            raise PermissionError
        selections = step["inputs"]
        values, deliveries, inherited = await step_inputs(
            scope, parent, source, attempt.agent_id, selections
        )
        if sorted(deliveries.values()) != step["deliveries"] or fingerprint(values) != fingerprint(
            attempt.intent["route"].get("inputs") or {}
        ):
            raise PermissionError
    answers = (op.delivery or {}).get("answers", {})
    sources = {}
    for remote in run.validated or {}:
        local = (run.mapping or {}).get(remote, remote)
        if agent and dify.absent(run.inputs.get(local)):
            sources[remote] = {"source": "default"}
        elif local in answers:
            sources[remote] = {"source": "answer", "field": local}
        elif local in selections and local not in inherited:
            selected = selections[local]
            if isinstance(selected, dict) and "result_ref" in selected:
                sources[remote] = {"source": "result", **selected}
            else:
                sources[remote] = {"source": "file", "versions": selected}
        elif local in run.inputs:
            sources[remote] = {"source": "input", "field": local}
        else:
            sources[remote] = {"source": "query"}
    return sources


async def dispatch(lease: ExecutionLease, attempt: ExecutionAttempt, actor: str) -> bool:
    key = attempt.intent["external_operation"]

    async def owned_operation(db: AsyncSession) -> ExternalOperation:
        # A late worker cannot replace a newer check or extend the verification clock.
        current = await db.get(ExecutionAttempt, lease.attempt_id, with_for_update=True)
        if (
            not current
            or current.status != "running"
            or current.lease_epoch != lease.epoch
            or not current.lease_until
            or current.lease_until <= datetime.now(UTC)
        ):
            raise PermissionError
        return await operation(db, lease, key)

    async def agent_answer(client: httpx.AsyncClient) -> str:
        # A local stop can precede the first SSE frame. Keep reading only long enough
        # to obtain the ID needed for a best-effort stop of the original request.
        stream = asyncio.create_task(dify.execute(client, "agent", run))
        try:
            answer = await asyncio.shield(stream)
        except asyncio.CancelledError:
            run.on_answer = None
            if state == "unknown" and not run.remote_id:
                with suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(stream, timeout=4)
            raise
        finally:
            if not stream.done():
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)
        async with async_session_maker() as db:
            if await stop_requested(db, lease):
                raise asyncio.CancelledError
        return answer

    async def stop_remote(client: httpx.AsyncClient, kind: str) -> bool:
        try:
            async with asyncio.timeout(4):
                return await cancel(client, kind, run)
        except Exception:
            # Only an explicit terminal reply confirms remote cancellation.
            return False

    async def record_remote_id(remote_id: str) -> None:
        async with async_session_maker.begin() as db:
            op = await owned_operation(db)
            if op.state != "unknown" or op.remote_id not in (None, remote_id):
                raise PermissionError
            op.remote_id = remote_id
            if adapter == "agent" and await stop_requested(db, lease):
                raise asyncio.CancelledError
            if adapter == "a2a":
                op.remote_session = run.session

    async def progress(event: dict[str, Any]) -> None:
        async with async_session_maker.begin() as db:
            op = await owned_operation(db)
            if op.state != "unknown":
                raise PermissionError
            if event["event"] == "tool_activity":
                await append_event(
                    db,
                    attempt.conversation_id,
                    event_type="tool_activity",
                    actor_user_id=actor,
                    attempt_id=attempt.id,
                    task_id=attempt.task_id,
                    session_id=attempt.session_id,
                    run_id=attempt.run_id,
                    instance_id=attempt.instance_id,
                    data={k: v for k, v in event.items() if k != "event"},
                )
                return
            delivery = op.delivery or {}
            if adapter == "hermes":
                event = {**event, "elapsed_ms": int((time.monotonic() - started) * 1000)}
            events = delivery.get("workflow_events", [])
            op.delivery = {
                **delivery,
                "workflow_events": [
                    *events[-511:],
                    {**event, "at": utc_isoformat(datetime.now(UTC))},
                ],
            }

    run = Run(attempt.intent["content"], key, on_started=record_remote_id, on_progress=progress)
    state = "denied"
    output = None
    started = time.monotonic()
    adapter = "unresolved"
    stopping = False
    file_inputs: dict[str, Any] = {}
    managed: dict[dify_files.Version, str] = {}
    attachment = None

    async def before_send(request: httpx.Request) -> None:
        nonlocal state
        async with async_session_maker.begin() as db:
            op = await operation(db, lease, key)
            scope, task, item = await authorize(db, lease, op, actor, stopping=stopping)
            if not item.permits(request.url):
                raise PermissionError
            await authenticate(db, request, item, actor, lease.org_id)
            if request.method == "POST" and not stopping and not a2a.is_poll(request):
                if op.state != "pending":
                    raise PermissionError
                if attempt.enforce_write_policy:
                    from cubeplex.services.worker_approval import resume_answer
                    from cubeplex.services.write_approval import external_question

                    answer = await resume_answer(db, attempt)
                    if await external_question(db, lease, actor, answer):
                        raise PermissionError("Approval required")
                if managed:
                    if not item.allow_attachment:
                        raise PermissionError
                    for version, expected in managed.items():
                        current = await authorized_version(scope, *version, task)
                        if current.object_key != expected:
                            raise PermissionError
                    await workflow_sources(scope, task, attempt, op, run, agent=True)
                if item.kind == "agent" and request.url.path.endswith("/files/upload"):
                    # Keep the operation pending until the actual chat request.
                    return
                if item.kind == "agent" and not run.direct_files and not run.session:
                    assert run.validated is not None
                    op.delivery = {
                        **(op.delivery or {}),
                        "agent_session": {
                            "form": {
                                k: run.parameters[k]
                                for k in ("user_input_form", "file_upload", "system_parameters")
                                if k in run.parameters
                            },
                            "inputs": run.inputs,
                            "files": {
                                name: run.validated[name]
                                for name in dify_files.groups(run.parameters, run.validated)
                            },
                        },
                    }
                if file_inputs:
                    op.delivery = {**(op.delivery or {}), "agent_file_inputs": file_inputs}
                if object_key:
                    if (
                        not item.allow_attachment
                        or op.file_id != file.file_id
                        or op.version != file.version
                    ):
                        raise PermissionError
                    op.delivery = {
                        **(op.delivery or {}),
                        "attachment_delivery": {
                            "file_id": file.file_id,
                            "version": file.version,
                            "media_type": run.media_type,
                            "mode": "extracted_text" if run.extracted else "original",
                        },
                    }
                await audit(scope, op, "unknown")
                if item.kind == "hermes" and not run.session:
                    # Pin the fresh session before transmission for crash recovery.
                    op.previous_id = op.remote_session = None
                if item.kind == "a2a":
                    sources = await workflow_sources(scope, task, attempt, op, run)
                    if sources:
                        op.delivery = {**(op.delivery or {}), "input_sources": sources}
                if item.kind in dify.MODES:
                    sources = await workflow_sources(
                        scope, task, attempt, op, run, agent=item.kind == "agent"
                    )
                    op.delivery = {
                        **(op.delivery or {}),
                        "form_revision": fingerprint(run.form),
                        "input_sources": sources,
                    }
                op.delivery = {
                    **(op.delivery or {}),
                    "rpc": run.a2a_rpc,
                    "verify_until": utc_isoformat(datetime.now(UTC) + VERIFICATION_WINDOW),
                }
                op.state = state = "unknown"
            if run.remote_id:
                op.remote_id = run.remote_id

    try:
        async with async_session_maker.begin() as db:
            op = await operation(db, lease, key)
            if op.state != "pending":
                raise PermissionError
            scope, task, item = await authorize(db, lease, op, actor)
            adapter = item.kind
            run.session = op.remote_session
            run.actor = op.remote_user
            run.mapping = item.settings.get("input_mapping")
            run.profile = item.settings.get("remote_profile")
            run.inputs = {
                **(attempt.intent.get("route", {}).get("inputs") or {}),
                **(op.delivery or {}).get("answers", {}),
            }
            pinned = (op.delivery or {}).get("agent_session")
            if item.kind == "a2a" and run.inputs:
                run.validated = run.inputs
                sources = await workflow_sources(scope, task, attempt, op, run)
                run.text = json.dumps(
                    {"goal": run.text, "fields": run.inputs, "sources": sources},
                    ensure_ascii=False,
                    allow_nan=False,
                )
            object_key = None
            if item.kind == "agent" and op.file_id and op.version:
                attachment = (op.file_id, op.version)
            elif op.file_id and op.version:
                if item.kind != "a2a" or not item.allow_attachment:
                    raise PermissionError
                file = await authorized_version(scope, op.file_id, op.version, task)
                object_key = file.object_key
                if not object_key:
                    raise PermissionError
        client = await connection_client(
            item.endpoint, item.settings.get("ca_pem"), item.timeout_seconds, before_send
        )
        async with client:
            if object_key:
                store = get_objectstore_client()
                size, mime = await store.head_object(object_key)
                if size > LIMIT:
                    raise a2a.UnsupportedAttachment
                run.media_type = mime if file.call_key.startswith("upload:") else "text/plain"
                run.accept_extracted_text = bool((op.delivery or {}).get("accept_extracted_text"))
            if form := attempt.intent.get("agent_form"):
                run.direct_files = True
                # The remote conversation still validates against the original release.
                valid = await probe(client, item.kind) and dify.accepts_input(form, item.kind, run)
                if valid and not run.session:
                    current = await document(client, "parameters")
                    valid = all(current.get(key) == value for key, value in form.items())
                if not valid:
                    state = "dify_session"
                    raise PermissionError
                run.stoppable = True
                try:
                    file_inputs = await dify_files.prepare(client, run, attempt, actor, op)
                except Exception:
                    state = "dify_file"
                    raise PermissionError from None
            elif item.kind == "agent" and run.session:
                state = "dify_session"
                if not pinned or run.inputs or not await probe(client, item.kind):
                    raise PermissionError
                run.inputs = pinned["inputs"]
                if not dify.accepts_input(pinned["form"], item.kind, run):
                    raise PermissionError
                run.stoppable = True
                state = "denied"
            elif not await probe(client, item.kind, run, attachment=bool(object_key)):
                if item.kind == "a2a":
                    state = "a2a_unsupported"
                if item.kind in dify.MODES:
                    if (
                        item.kind == "agent"
                        and not item.allow_attachment
                        and any(
                            field["type"] in ("file", "file-list") for field in run.missing.values()
                        )
                    ):
                        state = "dify_file"
                        raise PermissionError
                    for name, field in run.missing.items():
                        for key, detail in item.settings.get("field_descriptions", {}).items():
                            if (run.mapping or {}).get(key, key) == name:
                                field["description"] = detail
                    state = "needs_input" if run.missing and item.settings else "dify_binding"
                raise PermissionError
            if item.kind == "agent" and not run.direct_files:
                assert run.validated is not None
                form = run.parameters
                variables = dify_files.groups(form, run.validated)
                if attachment or variables:
                    state = "dify_file"
                    published = item.settings["last_check"]["capabilities"]
                    if not item.allow_attachment or any(
                        form.get(k) != published.get(k)
                        for k in ("user_input_form", "file_upload", "system_parameters")
                    ):
                        raise PermissionError
                    versions = {
                        (ref["file_id"], ref["version"])
                        for group in variables.values()
                        for ref in group
                    }
                    if attachment:
                        versions.add(attachment)
                    async with async_session_maker.begin() as db:
                        op = await operation(db, lease, key)
                        scope, task, _ = await authorize(db, lease, op, actor)
                        rows = await dify_files.resolve_managed(scope, task, versions)
                        managed = {k: row.object_key for k, row in rows.items()}
                    await dify_files.prepare_managed(
                        client, run, form, rows, attachment, pinned["files"] if pinned else None
                    )
                    state = "denied"
            if object_key:
                data, actual = await store.download_file(object_key)
                if actual != mime or len(data) != size:
                    raise a2a.UnsupportedAttachment
                try:
                    validate(data, run.media_type)
                except Exception as exc:
                    raise a2a.UnsupportedAttachment from exc
                run.attachment = data
            try:
                for retry in (False, True):
                    try:
                        if item.kind == "hermes":
                            output = await hermes.execute(client, run)
                        elif item.kind == "a2a":
                            output = await a2a.execute(client, run)
                        elif item.kind == "agent":
                            async with worker_fragments.cache() as cache:

                                async def publish(text: str, replace: bool) -> None:
                                    if not await worker_fragments.publish(
                                        cache, attempt.id, text, replace=replace
                                    ):
                                        run.on_answer = None

                                run.on_answer = publish
                                output = await agent_answer(client)
                        else:
                            output = await dify.execute(client, item.kind, run)
                        break
                    except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout):
                        # Only failure to establish the initial connection proves non-delivery.
                        if run.remote_id or state != "unknown":
                            raise
                        async with async_session_maker.begin() as db:
                            op = await operation(db, lease, key)
                            await authorize(db, lease, op, actor)
                            if op.state != "unknown":
                                raise PermissionError from None
                            delivery = op.delivery or {}
                            op.delivery = {
                                **delivery,
                                "records": [
                                    *delivery.get("records", []),
                                    {
                                        "actor": actor,
                                        "at": utc_isoformat(datetime.now(UTC)),
                                        "action": "connect_failed",
                                        "conclusion": "not_executed",
                                    },
                                ],
                            }
                            op.state = state = "rejected" if retry else "pending"
                        if retry:
                            raise
                state = "success"
            except asyncio.CancelledError:
                if run.stoppable and run.remote_id:
                    stopping = True
                    # The lease watcher can cancel this worker while the stream is
                    # already handling the same durable stop. Finish one bounded request.
                    request = asyncio.create_task(stop_remote(client, item.kind))
                    try:
                        confirmed = await asyncio.shield(request)
                    except asyncio.CancelledError:
                        confirmed = await request
                    if confirmed:
                        state = "cancelled"
                raise
    except TargetChanged:
        state = "target_changed"
    except a2a.UnsupportedAttachment:
        state = "unsupported_file"
    except dify.Refusal as exc:
        state = exc.reason
    except Rejected:
        state = "rejected"
    except httpx.HTTPStatusError as exc:
        if adapter in dify.MODES and exc.request.method == "GET":
            if exc.response.status_code in (401, 403):
                state = "dify_credentials"
            elif exc.response.status_code == 404:
                state = "dify_binding"
        elif (
            exc.request.method == "POST"
            and not a2a.is_poll(exc.request)
            and exc.response.status_code in (400, 401, 403, 404, 422)
        ):
            state = "rejected"
    except Exception:
        # Never include provider content, bearer tokens or private URLs in worker traces.
        pass
    finally:
        logger.info(
            "external_call adapter={} duration_ms={}",
            adapter,
            int((time.monotonic() - started) * 1000),
        )
        async with async_session_maker.begin() as db:
            op = await owned_operation(db)
            if op.state in ("pending", "unknown") and (op.state == "pending" or state != "denied"):
                op.state = state
                op.remote_id = run.remote_id
                op.remote_session = run.session
                op.output = output
                if state == "unknown":
                    op.delivery = {
                        **(op.delivery or {}),
                        "verify_until": utc_isoformat(datetime.now(UTC) + VERIFICATION_WINDOW),
                    }
                if state in ("target_changed", "needs_input"):
                    op.delivery = {
                        **(op.delivery or {}),
                        "missing": run.missing,
                        "form_revision": fingerprint(run.form),
                    }
    if state in ("target_changed", "needs_input"):
        return True
    async with async_session_maker.begin() as db:
        op = await operation(db, lease, key)
        scope, task, _ = await authorize(db, lease, op, actor)
        if op.state == "success":
            await audit(scope, op, "success")
            task.result = op.output
            return False
        if op.state in ("rejected", "denied", "unsupported_file", "a2a_unsupported"):
            await audit(scope, op, "failed")
    raise RuntimeError("External result unavailable")
