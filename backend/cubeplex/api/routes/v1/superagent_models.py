from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import (
    require_member,
    require_org_admin,
    resolve_unambiguous_admin_org_id,
)
from cubeplex.credentials.dependencies import get_encryption_backend
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db import get_session
from cubeplex.llm.direct import ModelChoice, direct_models
from cubeplex.models import User

router = APIRouter(tags=["superagent-models"])
Session = Annotated[AsyncSession, Depends(get_session)]
Backend = Annotated[EncryptionBackend, Depends(get_encryption_backend)]


@router.get("/admin/superagent-models")
async def admin_models(
    user: Annotated[User, Depends(require_org_admin)], session: Session, backend: Backend
) -> list[ModelChoice]:
    org_id = await resolve_unambiguous_admin_org_id(user, session)
    return [entry.choice for entry in await direct_models(session, org_id, backend)]


@router.get("/ws/{workspace_id}/superagent-models")
async def workspace_models(
    ctx: Annotated[RequestContext, Depends(require_member)], session: Session, backend: Backend
) -> list[ModelChoice]:
    return [entry.choice for entry in await direct_models(session, ctx.org_id, backend)]
