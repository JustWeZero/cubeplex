# Auth, Identity & RBAC

**Read before modifying:** registration, login, CSRF, onboarding, invitations, API keys, org/workspace bootstrap, RBAC enforcement, or admin tooling.

## Identity model

`Organization → Workspace → Membership → User` is the workspace access path. Users can belong to more than one organization and more than one workspace. `OrganizationMembership` carries an organization role (`owner`, `admin`, or `member`); `Membership` carries the workspace role (`admin` or `member`).

Business data is scoped by `(org_id, workspace_id)` through `OrgScopedMixin` and `ScopedRepository[T]`. This is structural query isolation, not an ACL check added after a query. A user with several organization memberships must resolve an organization explicitly where the operation is organization-scoped; `AmbiguousOrgError` prevents silently choosing one.

## Sessions, OTP, and CSRF

Authentication uses fastapi-users with a JWT in the configurable, HTTP-only `cubeplex_auth` cookie. Registration and password login are rate-limited through Redis so limits are shared by backend replicas; frontend-forwarded requests are keyed by their original address in `X-Forwarded-For`. When email verification is enabled, registration issues a one-time password; `/verify-otp` verifies it and establishes the cookie session. `/resend-otp` deliberately returns success even when delivery fails, so it does not reveal whether an address exists.

CSRF uses double-submit cookies. `CSRFMiddleware` creates the configurable `cubeplex_csrf` cookie on a safe request when it is absent. A request with an auth cookie must send the same value in `X-CSRF-Token` for `POST`, `PUT`, `PATCH`, or `DELETE`.

## Registration and onboarding

For a new single-tenant installation, use `POST /api/v1/system/setup` before registration. The installation key is required outside development and tests. Configure only the lowercase SHA-256 hex digest in `CUBEPLEX_AUTH__SETUP_KEY_SHA256`. Never log the plaintext. When email verification is enabled, request a code from `POST /api/v1/auth/resend-otp` and include it as `otp` in setup. A pre-existing pending owner must first sign in and use the same email and password. A used installation missing its owner reports `recovery` and requires operator intervention.

After single-tenant setup, registration joins the organization and its public workspace as a member, creates a separate Personal workspace as admin, and returns the public workspace ID. Pass an organization invitation as `invite_token` to accept its role during registration. Organization admins change `registration_policy` on `PATCH /api/v1/admin/org`. Open registration accepts new users, `invite_only` requires a valid token, and `closed` rejects all new accounts. In multi-tenant mode it creates a user who needs onboarding. The authenticated user's `GET /api/v1/auth/me` response includes `needs_onboarding`, which is true until the user has a workspace membership.

`POST /api/v1/onboarding` provisions the first usable workspace:

- With no organization membership, the request needs `org_name`, `org_slug`, and `workspace_name`; it creates the organization and workspace.
- With an organization membership but no workspace membership, it needs only `workspace_name`; it creates a workspace in that organization.
- A user who already has a workspace receives `409 onboarding_not_required`.

Multi-tenant deployments skip initial setup. In a single-tenant deployment, creating an additional organization may require the multi-org license; the setup guard serializes owner creation.

### Reproduce first-install checks

From `backend/` with isolated PostgreSQL, Redis and object storage, run
`uv run pytest tests/e2e/test_initial_setup.py tests/e2e/test_single_tenant_register.py tests/e2e/test_onboarding.py --no-cov`.
The PostgreSQL test role must be able to create temporary databases.
The setup fixture migrates a new database to `6130134a0ea5`, checks the original
`default-ws` row, prepares each upgrade scenario and migrates to head.
Both the untouched placeholder and the empty case must return one 201 and
one 409 under concurrent setup. An existing admin without an owner can sign
in but cannot reopen setup. A forced membership failure rolls back the user
and receipt, and the original key works exactly once on retry.

The same fixture verifies both email verification modes, invitation replay and all three registration policies. It signs in again after losing public access and checks that sign-in does not restore the grant.

## Workspace scoping and RBAC

Business routes use `/api/v1/ws/{workspace_id}/...`. The workspace ID is a path parameter, never a request header. `request_context` resolves membership and provides the user, organization ID, workspace ID, and role. A missing workspace is a 404; a workspace the caller cannot access is a 403.

Organization-admin routes remain separate under `/api/v1/admin/...` even when they share a lower-level service with a workspace route. Do not introduce a `scope` query parameter or a route-level role switch to combine them.

## Key endpoints

- `POST /api/v1/auth/register`, `/login`, `/logout`
- `POST /api/v1/auth/verify-otp`, `/resend-otp`
- `GET` and `PATCH /api/v1/auth/me`
- `POST /api/v1/onboarding`
- `GET /api/v1/system/info` (public): `setup_state`, `setup_key_required`, `setup_email_verification_required`, `deployment_mode`, `version`, `sandbox_enabled`, `password_policy`, `edition`, `features`, and `public_base_url`
- `GET`, `POST`, and `DELETE /api/v1/me/api-keys...`
- `POST /api/v1/admin/orgs/invites` and `POST /api/v1/orgs/invites/accept`
- `/api/v1/ws/{workspace_id}/...` for scoped business operations

Personal-access API key plaintext is returned only once when it is created. Store it immediately; later list responses expose its prefix, last-use time and optional expiry. Pass a future, timezone-aware `expires_at` to issue a time-limited key. It cannot mint other keys. Every Bearer request checks expiry, and multi-agent streams recheck the key during delivery.

## Org invites

An organization admin creates an invite with an `admin` or `member` role; owners cannot be assigned by an invite. An authenticated recipient accepts a valid, unexpired single-use token at `/api/v1/orgs/invites/accept`. Accepting an org invitation may leave the user needing workspace-only onboarding.

## Credential vault

System credentials use `org_id=NULL` and the partial unique index `uq_credential_system_kind_name`. Reuse the same vault pattern for a new credential kind. For key rotation, see [quick-reference.md](quick-reference.md#vault-key-rotation).
