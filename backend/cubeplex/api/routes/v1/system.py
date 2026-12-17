"""Public deployment capabilities and first-owner setup."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi_users.authentication import Strategy
from pydantic import EmailStr, Field, SecretStr, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.api.middleware.rate_limit import REGISTER_LIMIT, limiter
from cubeplex.api.routes.v1.onboarding import OnboardingRequest, OnboardingResponse
from cubeplex.api.schemas.system import SystemInfoResponse
from cubeplex.auth.dependencies import optional_current_user
from cubeplex.auth.email_otp import is_email_verification_enabled
from cubeplex.auth.jwt import auth_backend
from cubeplex.auth.users import UserManager, get_user_manager
from cubeplex.db import get_session
from cubeplex.models import User
from cubeplex.services.initial_setup import claim, needs_key, setup_state

router = APIRouter(prefix="/system", tags=["system"])

# v1 hardcoded; bump on release. Kept in sync with backend/pyproject.toml.
_CUBEPLEX_VERSION = "0.11.0"


@router.get("/info", response_model=SystemInfoResponse)
async def get_system_info(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SystemInfoResponse:
    mode = getattr(request.app.state, "deployment_mode", "single_tenant")
    from cubeplex.auth.password_policy import get_password_policy
    from cubeplex.config import config
    from cubeplex.plugins.license import get_edition, get_features

    state = await setup_state(session, mode)
    return SystemInfoResponse(
        setup_state=state,
        setup_key_required=state == "required" and needs_key(),
        setup_email_verification_required=state == "required" and is_email_verification_enabled(),
        deployment_mode=mode,  # type: ignore[arg-type]
        version=_CUBEPLEX_VERSION,
        sandbox_enabled=config.get("sandbox.enabled", False),
        password_policy=get_password_policy(),  # type: ignore[arg-type]
        edition=get_edition(),
        features=get_features(),
        public_base_url=str(config.get("public_base_url", "")).rstrip("/"),
        desktop_bridge_enabled=bool(config.get("desktop.bridge_enabled", True)),
        min_desktop_version=config.get("desktop.min_version", None),
    )


class SetupRequest(OnboardingRequest):
    sandbox_mode: Literal["per_user"] = "per_user"
    org_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=64)]
    org_slug: str = Field(max_length=32)
    workspace_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
    ]
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    email: EmailStr
    password: SecretStr
    setup_key: SecretStr = SecretStr("")
    otp: SecretStr = SecretStr("")


@router.post("/setup", response_model=OnboardingResponse, status_code=201)
@limiter.limit(REGISTER_LIMIT)
async def setup(
    request: Request,
    body: SetupRequest,
    manager: Annotated[UserManager, Depends(get_user_manager)],
    actor: Annotated[User | None, Depends(optional_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    strategy: Annotated[Strategy[User, str], Depends(auth_backend.get_strategy)],
) -> JSONResponse:
    user, workspace_id = await claim(
        session,
        request.app.state.deployment_mode,
        manager,
        actor,
        org_name=body.org_name,
        org_slug=body.org_slug,
        workspace_name=body.workspace_name,
        email=body.email,
        display_name=body.display_name,
        password=body.password.get_secret_value(),
        setup_key=body.setup_key.get_secret_value(),
        otp=body.otp.get_secret_value(),
    )
    login = await auth_backend.login(strategy, user)
    response = JSONResponse({"workspace_id": workspace_id}, status_code=201)
    response.headers["set-cookie"] = login.headers["set-cookie"]
    return response
