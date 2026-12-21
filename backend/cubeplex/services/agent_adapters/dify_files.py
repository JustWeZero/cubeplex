"""Resolve files within the authorized conversation or task before Dify delivery."""

from pathlib import PurePath
from typing import Any

import httpx

from cubeplex.db.engine import async_session_maker
from cubeplex.models import AgentTask, ExecutionAttempt, ExternalOperation
from cubeplex.models.attachment import Attachment
from cubeplex.objectstore import get_objectstore_client
from cubeplex.repositories.attachment import AttachmentRepository
from cubeplex.services.orchestration.files import authorized_version
from cubeplex.services.orchestration.tasks import TaskScope

from .wire import Run, identifier, read_document

Data = dict[str, Any]


def file_type(row: Attachment) -> str:
    media = row.mime_type.partition("/")[0]
    if media in ("image", "audio", "video"):
        return media
    if row.kind == "document" or PurePath(row.filename).suffix.lower() in {
        ".doc",
        ".xls",
        ".ppt",
        ".pptx",
    }:
        return "document"
    return "custom"


def allowed(row: Attachment, spec: Data, system: Data) -> bool:
    kind = file_type(row)
    prefix = kind + "_" if kind in ("image", "audio", "video") else ""
    size = system.get(prefix + "file_size_limit")
    extensions = spec.get("allowed_file_extensions")
    types = spec.get("allowed_file_types")
    methods = spec.get("allowed_file_upload_methods")
    extension = PurePath(row.filename).suffix.lower()
    return (
        isinstance(methods, list)
        and "local_file" in methods
        and isinstance(types, list)
        and (kind in types or "custom" in types)
        and (
            kind != "custom"
            and kind in types
            and (extensions in (None, []) or "custom" in types)
            or isinstance(extensions, list)
            and any(
                isinstance(x, str) and "." + x.strip().lower().lstrip(".") == extension
                for x in extensions
            )
        )
        and (size is None or type(size) in (float, int) and row.size_bytes <= size * 1048576)
    )


def valid_group(rows: list[Attachment], spec: Data, system: Data, limit: object) -> bool:
    return (limit is None or type(limit) is int and len(rows) <= limit) and all(
        allowed(row, spec, system) for row in rows
    )


def groups(form: Data, values: Data) -> dict[str, list[Any]]:
    result = {}
    for entry in form["user_input_form"]:
        widget, spec = next(iter(entry.items()))
        name = spec["variable"]
        if widget in ("file", "file-list") and name in values:
            result[name] = [values[name]] if widget == "file" else values[name]
    return result


def valid_files[K](form: Data, values: Data, ids: list[K], rows: dict[K, Attachment]) -> bool:
    system = form.get("system_parameters") or {}
    if not isinstance(system, dict):
        return False
    if ids:
        spec = form.get("file_upload")
        if (
            not isinstance(spec, dict)
            or spec.get("enabled") is not True
            or not valid_group([rows[key] for key in ids], spec, system, spec.get("number_limits"))
        ):
            return False
    variables = groups(form, values)
    for entry in form["user_input_form"]:
        widget, spec = next(iter(entry.items()))
        if keys := variables.get(spec["variable"]):
            limit = 1 if widget == "file" else spec.get("max_length")
            if not valid_group([rows[key] for key in keys], spec, system, limit):
                return False
    return True


async def upload(
    client: httpx.AsyncClient, run: Run, row: Attachment, *, text: bool = False
) -> Data:
    store = get_objectstore_client()
    data, mime = await store.download_file(row.object_key)
    if len(data) != row.size_bytes or mime != row.mime_type:
        raise ValueError
    if text:
        row = row.model_copy(update={"mime_type": "text/plain"})
    return await upload_content(client, run, row, data)


async def upload_content(client: httpx.AsyncClient, run: Run, row: Attachment, data: bytes) -> Data:
    mime = row.mime_type
    async with client.stream(
        "POST",
        "files/upload",
        data={"user": run.actor or run.operation},
        files={"file": (row.filename, data, mime)},
        follow_redirects=False,
    ) as response:
        remote = identifier((await read_document(response)).get("id"))
    return {"type": file_type(row), "transfer_method": "local_file", "upload_file_id": remote}


async def prepare(
    client: httpx.AsyncClient,
    run: Run,
    attempt: ExecutionAttempt,
    actor: str,
    op: ExternalOperation,
) -> Data:
    assert run.validated is not None
    form = attempt.intent["agent_form"]
    variables = groups(form, run.validated)
    ids = attempt.intent["attachment_ids"]
    if not variables and not ids:
        return {}
    rows = {}
    async with async_session_maker() as db:
        repo = AttachmentRepository(db, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
        for key in {*ids, *(i for group in variables.values() for i in group)}:
            row = await repo.get_in_conversation(
                conversation_id=attempt.conversation_id, attachment_id=key
            )
            if not row or row.status != "attached" or row.uploader_user_id != actor:
                raise PermissionError
            rows[key] = row
    if not valid_files(form, run.validated, ids, rows):
        raise ValueError
    saved = (op.delivery or {}).get("agent_file_inputs", {})
    refs: Data = {}
    for name, keys in variables.items():
        if run.session:
            refs[name] = saved[name]
        else:
            uploaded = [await upload(client, run, rows[key]) for key in keys]
            refs[name] = uploaded if isinstance(run.validated[name], list) else uploaded[0]
    run.validated.update(refs)
    run.files = [await upload(client, run, rows[key]) for key in ids]
    return refs


Version = tuple[str, int]


async def resolve_managed(
    scope: TaskScope, task: AgentTask, versions: set[Version]
) -> dict[Version, Attachment]:
    rows = {}
    for key in sorted(versions):
        op = await authorized_version(scope, *key, task)
        if op.call_key.startswith("upload:"):
            row = await scope.db.get(Attachment, op.call_key.removeprefix("upload:"))
            assert row is not None
        else:
            # publish_file writes UTF-8 text with the object store's default MIME.
            assert op.object_key
            size, mime = await get_objectstore_client().head_object(op.object_key)
            row = Attachment(
                filename=op.name,
                object_key=op.object_key,
                mime_type=mime,
                size_bytes=size,
                kind="document",
            )
        rows[key] = row
    return rows


async def prepare_managed(
    client: httpx.AsyncClient,
    run: Run,
    form: Data,
    rows: dict[Version, Attachment],
    attachment: Version | None,
    saved: Data | None = None,
) -> None:
    assert run.validated is not None
    # Check all groups before any upload, including the per-message attachment.
    variables = groups(form, run.validated)
    values: Data = {}
    for name, refs in variables.items():
        keys = [(ref["file_id"], ref["version"]) for ref in refs]
        values[name] = keys if isinstance(run.validated[name], list) else keys[0]
    if not valid_files(form, values, [attachment] if attachment else [], rows):
        raise ValueError
    if saved is not None:
        if saved.keys() != variables.keys():
            raise ValueError
        run.validated.update(saved)
        if attachment:
            row = rows[attachment]
            run.files = [await upload(client, run, row, text=not row.conversation_id)]
        return
    remote = {
        key: await upload(client, run, row, text=not row.conversation_id)
        for key, row in rows.items()
    }
    for name, refs in variables.items():
        uploaded = [remote[(ref["file_id"], ref["version"])] for ref in refs]
        run.validated[name] = uploaded if isinstance(run.validated[name], list) else uploaded[0]
    if attachment:
        run.files = [remote[attachment]]
