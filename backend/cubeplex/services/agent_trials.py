"""Ephemeral Dify trials. No conversation, task, attachment or published revision is created."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import PurePath
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import Depends, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import Field

from cubeplex.cache import get_redis, get_redis_key_prefix
from cubeplex.config import config
from cubeplex.models.attachment import Attachment
from cubeplex.parsers.mime import sniff_mime_async
from cubeplex.services.agent_adapters import cancel, dify, dify_files, probe
from cubeplex.services.agent_adapters.network import apply_auth, connection_client
from cubeplex.services.agent_adapters.wire import Run
from cubeplex.services.agent_profiles import Data, Definition, Profiles, Strict
from cubeplex.services.attachments import classify_kind


class Message(Strict):
    turn: UUID
    version: int
    query: str = Field(min_length=1, max_length=64000)
    inputs: Data = {}
    confirmed: Literal[True]
    continuation: UUID | None = None


@dataclass
class Upload:
    payload: Annotated[str, Form()]
    files: list[UploadFile] | None = None


TrialUpload = Annotated[Upload, Depends()]


def prefix(s: Profiles, row: Definition) -> str:
    return f"{get_redis_key_prefix()}:trial:{s.org}:{s.ws}:{s.actor}:{row.id}:"


async def stop_trial(s: Profiles, row: Definition, turn: UUID) -> None:
    # The browser may request a stop while the multipart upload is still arriving.
    await get_redis().set(prefix(s, row) + str(turn) + ":stop", "1", ex=960)


async def prepare_files(
    run: Run, form: Data, files: list[UploadFile]
) -> tuple[dict[str, Attachment], list[str], dict[str, list[str]]]:
    assert run.validated is not None
    values = {} if run.session else run.validated
    groups = dify_files.groups(form, values)
    assigned = {key for group in groups.values() for key in group}
    rows = {}
    for index, file in enumerate(files):
        name = PurePath(file.filename or "").name
        if (
            not name
            or not file.size
            or file.size > config.get("attachments.max_file_bytes", 52428800)
        ):
            raise HTTPException(422, "Invalid trial file")
        mime = await sniff_mime_async(name, await file.read(8192))
        await file.seek(0)
        rows[str(index)] = Attachment(
            filename=name, mime_type=mime, size_bytes=file.size, kind=classify_kind(mime)
        )
    turn = [key for key in rows if key not in assigned]
    if not assigned <= rows.keys() or not dify_files.valid_files(form, values, turn, rows):
        raise HTTPException(422, "Invalid trial files")
    return rows, turn, groups


async def run_trial(s: Profiles, row: Definition, upload: Upload) -> StreamingResponse:
    try:
        message = Message.model_validate_json(upload.payload)
    except ValueError:
        raise HTTPException(422, "Invalid trial request") from None
    s.check_version(row, str(message.version))
    settings = row.draft
    if settings.get("protocol") != "agent":
        raise HTTPException(422, "Dify Agent required")
    check = settings.get("last_check") or {}
    try:
        token = await s.specialist_token(
            row,
            {
                "last_check": check,
                "credential_id": row.credential_id,
                "credential_revision": check.get("value_revision"),
            },
        )
    except ValueError:
        raise HTTPException(409, "Verify the draft first") from None
    base = prefix(s, row)
    key = base + str(message.turn)
    session_key = base + f"session:{message.version}:"
    await s.db.commit()
    redis = get_redis()
    form = check["capabilities"]
    run = Run(message.query, "trial-" + uuid4().hex, inputs=message.inputs, direct_files=True)
    if message.continuation:
        saved = await redis.get(session_key + str(message.continuation))
        if not saved or message.inputs:
            raise HTTPException(409, "Start a new trial")
        run.session, run.actor, run.validated = json.loads(saved)
    elif not dify.accepts_input(form, "agent", run):
        raise HTTPException(422, "Invalid trial inputs")
    files = upload.files or []
    rows, turn, groups = await prepare_files(run, form, files)
    timeout = settings["timeout_seconds"]
    if not await redis.set(key, "running", ex=timeout + 60, nx=True):
        raise HTTPException(409, "Trial already submitted")
    # Consume each continuation once. Never branch or retry an uncertain remote turn.
    if message.continuation and not await redis.delete(session_key + str(message.continuation)):
        raise HTTPException(409, "Start a new trial")

    queue: asyncio.Queue[Data | None] = asyncio.Queue()

    async def stopped() -> bool:
        return bool(await redis.exists(key + ":stop"))

    async def authorize(request: httpx.Request) -> None:
        if not request.url.path.endswith("/stop") and await stopped():
            raise ValueError
        apply_auth(request, "agent", token)

    async def progress(event: Data) -> None:
        if event["event"] == "tool_activity":
            await queue.put(event)

    run.on_progress = progress

    async def execute(client: httpx.AsyncClient) -> str:
        assert run.validated is not None
        if not await probe(client, "agent"):
            raise ValueError
        refs = {}
        for i, file in enumerate(files):
            refs[str(i)] = await dify_files.upload_content(
                client, run, rows[str(i)], await file.read()
            )
        for name, ids in groups.items():
            items = [refs[k] for k in ids]
            run.validated[name] = items if isinstance(run.validated[name], list) else items[0]
        run.files = [refs[k] for k in turn]
        return await dify.execute(client, "agent", run)

    async def produce() -> None:
        try:
            async with (
                asyncio.timeout(timeout),
                await connection_client(
                    settings["endpoint"], settings.get("ca_pem"), timeout, authorize
                ) as client,
            ):
                task = asyncio.create_task(execute(client))
                try:
                    while not task.done():
                        await asyncio.wait({task}, timeout=0.25)
                        if run.remote_id and await stopped():
                            async with asyncio.timeout(4):
                                await cancel(client, "agent", run)
                            raise ValueError
                    answer = task.result()
                    if not run.session or await stopped():
                        raise ValueError
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            continuation = str(uuid4())
            state = json.dumps([run.session, run.actor or run.operation, run.validated])
            await redis.set(session_key + continuation, state, ex=1800)
            await queue.put(
                {"answer": answer.replace(token, "[redacted]"), "continuation": continuation}
            )
        except Exception:
            await queue.put({"error": "unknown"})
        finally:
            await queue.put(None)

    async def stream() -> AsyncIterator[str]:
        worker = asyncio.create_task(produce())
        try:
            while (event := await queue.get()) is not None:
                yield json.dumps(event) + "\n"
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    return StreamingResponse(
        stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
