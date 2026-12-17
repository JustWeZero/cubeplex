"""Read results, managed versions and the operation log under current task visibility."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlmodel import col, select

from cubeplex import db
from cubeplex.api.schemas.orchestration import READ_ERRORS, InputError
from cubeplex.api.schemas.results import RESULT_EXAMPLE, AgentResultOut, FileOperationOut
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import require_member
from cubeplex.models import FileOperation
from cubeplex.objectstore import get_objectstore_client
from cubeplex.services.orchestration.files import audit, authorized_version
from cubeplex.services.orchestration.results import authorized_result
from cubeplex.services.orchestration.tasks import TaskScope

router = APIRouter(prefix="/ws/{workspace_id}", tags=["results"])
Member = Annotated[RequestContext, Depends(require_member)]


@router.get(
    "/results/{result_id}",
    response_model=AgentResultOut,
    response_model_exclude_unset=True,
    responses={**READ_ERRORS, 200: {"content": {"application/json": {"example": RESULT_EXAMPLE}}}},
)
async def result(result_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        return await authorized_result(TaskScope(session, ctx), result_id)


@router.get(
    "/managed-files/{file_id}/versions/{version}",
    response_class=Response,
    responses={
        **READ_ERRORS,
        200: {
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            }
        },
    },
)
async def download(file_id: str, version: int, ctx: Member) -> Response:
    async with db.async_session_maker() as session:
        op = await authorized_version(TaskScope(session, ctx), file_id, version)
    assert op.object_key
    data, _ = await get_objectstore_client().download_file(op.object_key)
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get(
    "/file-operations",
    response_model=list[FileOperationOut],
    responses={
        **READ_ERRORS,
        422: {
            "model": InputError,
            "description": "Supply task_id or file_id and valid pagination.",
        },
    },
)
async def operations(
    ctx: Member,
    task_id: str | None = None,
    file_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    if not task_id and not file_id:
        raise HTTPException(422)
    async with db.async_session_maker() as session:
        scope = TaskScope(session, ctx)
        query = select(FileOperation).where(
            FileOperation.org_id == ctx.org_id,
            FileOperation.workspace_id == ctx.workspace_id,
            FileOperation.actor_user_id == ctx.user.id,
        )
        if task_id:
            await scope.load(task_id)
            query = query.where(FileOperation.task_id == task_id)
        if file_id:
            query = query.where(FileOperation.file_id == file_id)
        rows = await session.scalars(
            query.order_by(col(FileOperation.created_at), col(FileOperation.id))
            .offset(offset)
            .limit(limit)
        )
        allowed = set()
        result = []
        for op in rows:
            if op.task_id not in allowed:
                try:
                    await scope.load(op.task_id)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    continue
                allowed.add(op.task_id)
            result.append(audit(op))
        return result
