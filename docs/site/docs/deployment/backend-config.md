---
sidebar_position: 4
title: Backend configuration
---

# Backend configuration reference

The backend is configured with [dynaconf](https://www.dynaconf.com/): a stack
of YAML files plus environment variables, merged in a fixed order. This page
is the full field reference. The [Docker Compose](./docker-compose.md) and
[Kubernetes](./kubernetes.md) guides only cover the handful of keys you must
set to get running and link back here for everything else.

## How configuration is layered

The active environment is chosen by `ENV_FOR_DYNACONF` (the deployment images
set it to `production`). For that environment, dynaconf loads and **deep-merges**
the following, in order — later sources win:

| Order | Source | Committed? | What goes here |
|---|---|---|---|
| 1 | `config.yaml` (`default:` block) | yes | Base defaults for every key. Don't edit. |
| 2 | `config.production.yaml` (`production:` block) | yes | Production-specific defaults (e.g. `cookie_secure: true`). Don't edit. |
| 3 | `config.production.local.yaml` | no (gitignored) | **Your non-secret overrides** — URLs, mode, tuning. |
| 4 | `config.production.secrets.yaml` | no (gitignored) | **Your secrets** — passwords, API keys, JWT/CSRF/vault material. |
| 5 | Environment variables (`CUBEPLEX_…`) | — | Highest precedence; override any key. |

You only ever author layers 3–5. The split between `local` and `secrets` is
purely organizational (safe-to-see vs sensitive) — dynaconf merges them the
same way.

:::note Env-section wrapper
The two operator files are keyed by the environment name, and set
`dynaconf_merge: true` so their values merge onto (rather than replace) the
defaults:

```yaml
dynaconf_merge: true
production:
  api:
    public_url: "https://cubeplex.example.com"
  auth:
    cookie_secure: true
```
:::

### How each deployment mode surfaces these

- **Docker Compose** mounts `config.production.local.yaml` and
  `config.production.secrets.yaml` straight into the backend container. You
  edit the files directly (see the [Compose guide](./docker-compose.md)).
- **Kubernetes** renders them for you: `backend.configOverrides` in
  `values.local.yaml` becomes the local (ConfigMap) file, and
  `backend.secrets` becomes the secrets (Secret) file. You never write the YAML
  by hand — see the [Kubernetes guide](./kubernetes.md#42-backend-non-secret-config).

## Environment variables

Any key is overridable by an environment variable: prefix `CUBEPLEX_`, and join
nesting levels with a **double underscore** `__`.

| Config key | Environment variable |
|---|---|
| `auth.jwt_secret` | `CUBEPLEX_AUTH__JWT_SECRET` |
| `auth.csrf_secret` | `CUBEPLEX_AUTH__CSRF_SECRET` |
| `redis.url` | `CUBEPLEX_REDIS__URL` |
| `sandbox.domain` | `CUBEPLEX_SANDBOX__DOMAIN` |
| `parsers.docling_serve.base_url` | `CUBEPLEX_PARSERS__DOCLING_SERVE__BASE_URL` |
| `social_login.google.client_id` | `CUBEPLEX_SOCIAL_LOGIN__GOOGLE__CLIENT_ID` |

Env vars win over every file, which makes them the right place for secrets you'd
rather not write to disk.

## Required in production

The install fails fast if these are empty. The backend also refuses to boot when
an auth signing secret is a known placeholder or has fewer than 32 characters:

| Key | Purpose |
|---|---|
| `auth.jwt_secret` | Signs session JWTs. `openssl rand -hex 32`; placeholders and values under 32 characters are rejected. |
| `auth.csrf_secret` | CSRF double-submit cookie. `openssl rand -hex 32`; placeholders and values under 32 characters are rejected. |
| `auth.vault_key` | Fernet key encrypting the MCP / credentials vault. |
| `database.password` | Postgres password (match your infra). |
| `redis.url` | Includes the Redis password. |
| `objectstore.access_key` / `access_secret` | S3 / rustfs credentials. |
| `llm.providers.*` | At least one working provider — see [LLM provider configuration](./overview.md#llm-provider-configuration). |

`sandbox.enabled` must be `true` (agent tool execution), and additional sandbox
settings are required based on `sandbox.provider`:

- **`cubepod` (deployment default):** `sandbox.cubepod.base_url` and
  `sandbox.cubepod.default_template` (defaults to `cubeplex-ubuntu24-desktop`)
  are required. `sandbox.cubepod.api_key` is optional (placeholder values are
  rejected if set).
- **`opensandbox`:** `sandbox.domain`, `sandbox.image`, and
  `sandbox.api_key` are required (placeholder values are rejected).
- **`local`:** intended for local development and testing only (runs commands
  in a local directory on the backend process without container isolation); no
  external endpoint or API key is required.

To turn on `sandbox.volume.enabled`, keep `dynaconf_merge: true` in the mounted
`config.production.local.yaml` and set `sandbox: {enabled: true, volume: {enabled: true}}`
under `production`. Setting
`CUBEPLEX_SANDBOX__VOLUME__ENABLED` directly can hide the required
`sandbox.enabled` value and prevent startup.

---

## Deployment & API

```yaml
deployment:
  mode: single_tenant     # single_tenant | multi_tenant
api:
  host: "0.0.0.0"
  port: 8000
  public_url: "https://cubeplex.example.com"
  transport_shutdown_timeout_seconds: 10
public_base_url: "https://cubeplex.example.com"
frontend_base_url: "https://cubeplex.example.com"
```

| Key | Default | Notes |
|---|---|---|
| `deployment.mode` | `single_tenant` | `single_tenant` auto-creates one org on first registration (OSS). `multi_tenant` mints a per-user org (cloud). |
| `api.host` / `api.port` | `0.0.0.0` / `8000` | Bind address inside the container. |
| `api.public_url` | `""` | The URL clients reach the backend at. Behind a reverse proxy, use the **proxy's** URL. |
| `api.transport_shutdown_timeout_seconds` | `10` | Maximum wait for HTTP requests and SSE streams to close before agent draining begins. |
| `public_base_url` | `http://localhost:8000` | Used to mint absolute URLs (OAuth redirects, etc.). |
| `frontend_base_url` | `http://localhost:3000` | Where the backend redirects browsers. |

### API documentation on an isolated network

Choose **Developer docs** in the workspace sidebar or open `/docs/guide` on the
Web host. Press `/` and search for a path or field. Select an operation to read
its inputs and responses. The guide opens directly in your browser.

Open **Start a multi-agent conversation** in the guide. Choose an available assistant from `GET /api/v1/ws/{workspace_id}/superagents`. Inspect its `/{agent_id}/workers` and query `/superagent-models` under the workspace prefix. On a trusted host set `CUBEPLEX_API_URL` (site URL including any proxy prefix), `CUBEPLEX_WORKSPACE_ID`, `CUBEPLEX_SUPERAGENT_ID` and `CUBEPLEX_TOKEN`. Copy the Python 3, JavaScript (Node.js 22+) or cURL (7.82+, PowerShell 7.3+) example. Each run submits a real trial order review and can incur charges. Use a test assistant with an authorized review Worker.

The example binds a conversation, sends a unique message key, reads `bootstrap` and resumes the conversation stream with `Last-Event-ID`. It deliberately disconnects and refreshes the task graph by `root_task_id`. Check every visible task, including child results after the Supervisor finishes. Read each `result_ref` under the same membership. Discard results if access changes. For human approvals, cancellation, retries and remote connection checks see the guide’s task and external service sections.

To reproduce on isolated test services, from `backend/` run `uv run pytest tests/e2e/test_agent_api_contracts.py --no-cov` with all three clients installed. The test uses HTTP, a member key and deterministic checkpoint output. Expect both “Supervisor finished” and “Specialist evidence” after reconnection, and HTTP 404 on an old result after withdrawal. This test does not contact live model or Worker providers.

For a server integration, sign in as a member of the target workspace and POST to `/api/v1/me/api-keys` with `{"label":"integration"}`. Optionally include `expires_at`, a future ISO 8601 timestamp with a time zone. Existing keys and keys issued without this field have no scheduled expiry. An expiring key cannot issue new keys. Save the returned `token` once in a secret store and send `Authorization: Bearer <token>`. It inherits all of the owner's memberships. Use an account with access only to the intended workspace. Revoke with DELETE `/api/v1/me/api-keys/{key_id}`. Expired keys still count toward the ten-key limit until deleted.

From the guide, open `/docs` for Swagger UI, `/redoc` for the reference or
`/openapi.json` for the schema. The backend serves the scripts, styles and images
itself. No internet connection is needed. Swagger's **Try it out** sends real
requests to this deployment. Start with `GET /health/live` to check connectivity.
Use a signed-in browser session on the same host for protected operations.
Swagger reads the current CSRF cookie for writes and sends it as `X-CSRF-Token`.
If a reverse proxy strips a URL prefix, set the ASGI `root_path` to that prefix
and forward these paths and their subpaths, including `/docs/oauth2-redirect`,
`/api` and `/health`. For example, open `/intranet/docs/guide` with the prefix
`/intranet`. Keep the pages and schema uncached and let the browser revalidate
local assets after upgrades.

To share a reference with someone who cannot reach the backend, choose
**Download offline API guide** in Swagger UI or download `GET /docs/offline`.
Copy just `cubeplex-api.html` and open it in a browser with JavaScript enabled.
The file includes the guide in Chinese and English and the OpenAPI definition.
Press `/` to search for a path, field or topic such as `result_ref`. Select
**Export OpenAPI** for the JSON. The file makes no API calls.

For a custom client, inspect the admission, snapshot, graph and result schemas
in the guide. Start the conversation stream with the snapshot `cursor` in
`Last-Event-ID`. Keep listening after the original Supervisor task completes.
Group the visible tasks by `root_task_id`. A delegated child links to its parent
through `parent_task_id`. A later Supervisor summary on the same instance links
to the earlier task through `follows`. Fetch each completed task's own `result_ref`.

To generate both files without starting the backend, use the same release,
configuration and installed extensions as the deployment.

```bash
# From backend/ in a checkout with dependencies installed
uv run --frozen cubeplex export-api-docs --output-dir ../tmp/exports

# Inside the backend image, from /app, with a writable output directory
python -m cubeplex.cli export-api-docs --output-dir /tmp/exports
```

Both commands write `cubeplex-api.html` and `openapi.json`. Regenerate after
upgrades or extension changes. The files describe the installed API surface.
Share them only with intended readers. Keep personal keys and session cookies
out of examples.

## Auth & sessions

```yaml
auth:
  jwt_secret: "…"          # required
  csrf_secret: "…"         # required
  vault_key: "…"           # required (Fernet key)
  cookie_secure: true      # MUST be false on plain HTTP
  jwt_lifetime_seconds: 2592000
  cookie_samesite: "lax"
  password_policy: "high"  # high | low
  rate_limit:
    login_per_minute: 5
    register_per_minute: 3
  email_verification:
    enabled: "auto"        # auto | true | false (auto = on iff email.backend == smtp)
    code_length: 6
    code_ttl_seconds: 600
    max_attempts: 5
```

| Key | Default | Notes |
|---|---|---|
| `auth.cookie_secure` | `true` (prod) | **Set `false` on plain HTTP**, or browsers silently drop the auth cookie. |
| `auth.jwt_lifetime_seconds` | `2592000` | Session lifetime (30 days). |
| `auth.cookie_name` / `csrf_cookie_name` | `cubeplex_auth` / `cubeplex_csrf` | Cookie names. |
| `auth.password_policy` | `high` | `high` enforces stronger passwords; `low` relaxes it. |
| `auth.rate_limit.*` | 5 / 3 per min | Login / register throttles. |
| `auth.email_verification.enabled` | `auto` | OTP email verification; `auto` turns on only when SMTP email is configured. |

## LLM providers

The full field reference — providers, presets, `default_model` /
`fallback_models` — lives in
[LLM provider configuration](./overview.md#llm-provider-configuration). Two
extras defined at the config layer:

```yaml
llm:
  model_presets:
    tiers:
      lite: { enabled: true, primary: "provider/model-id", fallbacks: [] }
      pro:  { enabled: true, primary: "provider/model-id", fallbacks: ["provider/backup"] }
    default_preset: pro
```

`model_presets` seeds the tiered lite/flash/pro/max presets into the system
org's settings (what users pick from in the model selector); each tier is a
primary model ref plus ordered fallbacks. `default_preset` is the tier applied
when none is chosen.

## Database, Redis & object store

```yaml
database:
  host: "postgres"        # Docker/K8s service name
  port: 5432
  user: "cubeplex"
  name: "cubeplex"
  password: "…"           # required
  pool_size: 10
  max_overflow: 20
redis:
  url: "redis://:<password>@redis:6379/0"   # required
  key_prefix: "cubeplex"
objectstore:
  provider: "s3"          # s3 | oss
  endpoint: "http://rustfs:9000"
  bucket: "cubeplex"
  region: "us-east-2"
  access_key: "…"         # required
  access_secret: "…"      # required
```

With the bundled infra, `database.host`, `redis.url`, and
`objectstore.endpoint` point at the in-cluster service names — leave them alone
unless you renamed the services or use external backends. Postgres must be the
`pgroonga + pgvector` image (conversation search runs `CREATE EXTENSION`); the
bundled charts already use it.

## Independent conversation workers

Multi-agent admission is on by default. After migration Compose and Helm start the API, dispatcher and both worker pools from the same image. The queue broker has separate storage and credentials from event Redis. Give each deployment a unique `redis.key_prefix`. For an external Helm broker, set `workers.brokerSecret` to a Secret containing `broker_url`. Restart API and workers after rotation.

Run `deploy/docker-compose/scripts/smoke-test.sh` or `deploy/kubernetes/scripts/smoke-test.sh` after startup. Both verify local documentation assets and check the migrated outbox, Redis, broker and object bucket from each pool. Unauthenticated HEAD requests check connectivity to the sandbox gateway and explicit `multi_agent.allowed_model_base_urls`. If the list is empty the model check is skipped. Verify model access and sandbox execution separately with a real task.

On a disposable installation stop the dispatcher, send a message and refresh Tasks. Check `queue_wait` on `GET /api/v1/ws/{ws}/tasks/{task_id}`. Expect `dispatcher` before dispatch, `broker` until delivery confirmation and `worker` until pickup. These stages alone cannot confirm an outage. Repeat with the broker or the relevant pool stopped. Cancel one queued task and restore services. Verify the cancellation holds and the other task produces one result. The API never executes queued steps.

Conversations, tasks and inbox recovery no longer use a deployment workspace allowlist. The dispatcher checks up to 32 deferred deliveries per batch and resumes only authorized work in active conversations. Changes to distribution or member access may invalidate an old cursor with HTTP 409 or `snapshot_required`. Clear cached messages, tasks and approvals, then reload `/bootstrap` before resuming. Revocation preserves history. Only currently authorized records remain readable.

Supervisors and specialists resolve connections and instance variables for the acting user and workspace. Republish after a Skill version or MCP tool fingerprint changes. Users must supply their own personal authorization when required. The publisher’s OAuth credentials are never a fallback. Automatic summaries can only read delivered evidence.

- **Linux development** — Set `CUBEPLEX_MULTI_AGENT__BROKER_URL`. In separate terminals under `backend/`, run `make dispatcher`, `make worker` and `make start`. The development pool consumes all five queues. A busy pool has no reserved interactive slots.

#### Supervisor rollout and rollback

The fresh Compose configuration example enables `multi_agent.supervisor_ready` for matching releases. Existing installations and Helm default to closed. During upgrades set `CUBEPLEX_MULTI_AGENT__SUPERVISOR_READY=false` on all API replicas (Helm `backend.env`). New autonomous goals and trials receive HTTP 409. Existing receipts, approvals, checks and summary-only conversations remain available.

1. Back up the database and vault keys. Run `alembic upgrade head` with the new image. Keep old queue consumers until existing commands finish. Leave old drafts and task snapshots unchanged.
2. Deploy the new API, dispatcher, both worker pools and frontend. Verify matching versions and check `python -m cubeplex.workers.monitor` for the queues below. Only then set the flag to `true` and restart API replicas.
3. To roll back, set it to `false` and restart the API first. Keep the current stack running while work drains. Save the monitor output and this read-only inventory before and after the drain in restricted incident records.

```sql
SELECT a.workspace_id, a.task_id, a.id AS attempt_id, a.status, a.deadline,
       op.id AS operation_id, op.state, op.remote_id
FROM execution_attempts a
LEFT JOIN external_operations op ON op.attempt_id = a.id
WHERE (a.queue LIKE 'flow.%' AND a.status IN
       ('queued','running','waiting','blocked','preparing','reconciling'))
   OR op.state = 'unknown'
ORDER BY a.workspace_id, a.id;
```

Resolve pending approvals under the original identity. For an unknown operation inspect `GET /api/v1/ws/{ws}/tasks/{task_id}/external` and use the authorized `POST /api/v1/ws/{ws}/tasks/{task_id}/reconcile` with `query` or an evidence-backed `record`. Never resend. If uncertainty remains, keep the compatible stack available. Roll back binaries only after the inventory clears and queues drain. Retain expanded tables and history. Never downgrade the database or grant additional access to finish the drain.

Compose and Helm dedicate one pool to `interactive,flow.interactive,host.interactive` and another to `agent,external,background,maintenance,flow.agent,flow.external,host.agent`. Reserve model concurrency separately. Check API readiness at `/health/ready`, dispatcher progress and broker connectivity in `dispatcher`, and Celery responses in `interactive` and `worker` with `docker compose ps` or `kubectl get pods`. A healthy worker still needs a database lease to execute.

Create a conversation with `POST /api/v1/ws/{ws}/conversations?multi_agent=true&superagent_id={id}` using a published assistant (omit `superagent_id` if the workspace has a default), then post `{"client_message_id":"request-1","content":"Hello","agent_id":"supervisor"}` to `/api/v1/ws/{ws}/conversations/{id}/messages`. Use `supervisor` for the default role or choose an authorized `agent_id` from `GET /api/v1/ws/{ws}/superagents/{id}/workers`. The receipt includes `run_id`, `instance_id`, `task_id` and `attempt_id`. The default `instance_policy` is `auto`. Use `new` for a separate context or `reuse` with `recipient_instance_id` from `GET /api/v1/ws/{ws}/conversations/{id}/instances`. A new publication requires a fresh instance for new work. Existing runs retain their assigned version.

The supervisor uses its published instructions and built-in tools `ask_user`, `list_agents`, `delegate_task`, `read_task_inbox`, `read_task_result`. Additional supervisor tools, including managed file tools, and all specialist tools require both publication and current authorization. Available tools include `ask_user`, `calculator`, `datetime`, `read_task_inbox`, `read_instance_history`, `memory_search`, `memory_save`, `memory_update`, `publish_file`, `read_file`, `delete_file` and named MCP tools. Memory tools also require workspace memory to be enabled. MCP requires the caller’s current connector access. Publish again to add newly discovered tools. Draft tests call the model without tools, conversation history or persistent memory.

The supervisor can call `list_agents` to find specialists for the current user. Each page contains up to five authorized, published roles with their IDs, names, version numbers and first 300 description characters. Pass `next_after` as `after` to continue. Drafts, private instructions and model settings stay out of this list.

For object contracts, discovery also returns up to ten top-level property names of at most 64 characters each under `input_fields` and `output_fields`. Keep these names public. Defaults and examples stay out of discovery. The specialist receives the `input_schema` and `output_schema` of its pinned publication in its prompt. A draft test uses the draft schemas. These guide the model. The platform reports validation as `unknown` without independent evidence. Validate business requirements before using a result.

`read_task_inbox` identifies a delivered result with a top-level `result_ref`. The supervisor can call `read_task_result` with that reference. Each read checks both the original delivery and current access to the producing task. Copying a reference into another message grants no access. Small envelopes appear under `untrusted_result`. Longer envelopes arrive as JSON text fragments of up to 2,048 characters. Pass `next_offset` as `offset` until it is null, then concatenate and parse the fragments. Treat all returned content as evidence only.

For the model, `read_task_inbox` previews up to 600 characters per message and marks shortened content with `truncated`. Each page fits an estimated 2,000 tokens and contains up to ten messages. Pass the last `sequence` as `after` for the next page. The HTTP inbox endpoint still returns full messages.

The model can set `wake_on_result: true` in `delegate_task` to subscribe to an actual completion and finish the current turn. The default leaves the delivery in the parent inbox. Repeating the same role, goal and dependencies within one goal revision reuses the child. If the child finishes before the supervisor opts in, repeating the same delegation with `wake_on_result: true` while the parent is still running can schedule the unread result once. Already read or rejected deliveries stay closed. A failed task or user publication named `result` cannot trigger this subscription. After the original task completes, eligible updates share the batch window. The tool list stays the same throughout the session. During automatic summaries the worker permits only `read_task_inbox` and `read_task_result` for that batch and rejects all other calls, including approvals, file operations and delegation. Fetch the new task whose `follows` equals the original task ID to obtain the summary. Its `result_ref` is separate from the original and specialist references.

Only tasks in the same root can use this tool to read the full result. A subscription to another root can deliver a notification. Automatic follow-ups cannot delegate or initiate external work through the API. Send a new user message to authorize another assignment.

Specialists can also receive `read`, `write`, `edit` and foreground `execute`. Each instance gets a private OpenSandbox or CubePod sandbox on first use, even in shared workspace mode. Local execution is disabled. Instance shells receive no workspace or user environment variables. Commands that require confirmation or are denied by policy cannot run. Editing a local copy never changes a managed version. Use `publish_file` with the expected version to share changes.

The cleanup loop retains private files during waits and for seven days after success or fourteen days after failure or cancellation. Reused instances keep files until all retention periods expire. Budget for running containers during retention. Enable persistent volumes to survive container loss. Operators must reclaim orphaned OpenSandbox volumes when the provider cannot delete them. Managed versions are stored separately.

Retry with the same ID, content and routing fields. Changing the target on a retry returns 409. Existing single-agent conversations keep their original behavior.

During outages the API never runs queued work. The default `multi_agent.max_queued_per_workspace` is 32 queued or blocked interactive and agent requests. A full queue rejects new requests with 429. Reads and cancellation remain available. The dispatcher checks each saved deadline when it resumes. Pause new submissions before rolling back. Drain or cancel remaining work before stopping the dispatcher and workers. Retain the history and pending deliveries.

### Adapter credentials

Run the operator command in a backend container connected to the intended deployment. The API and workers must share the database and `auth.vault_key`. Replace `cubeplex` with the expected database name and `acme` with the slug of the organization that owns the workspace. The command checks the configured and connected database names. It cannot select a different database.

Enter the raw token at the hidden prompt. Use a distinct name for each Dify app, Hermes server or authenticated A2A service.

```bash
docker compose exec backend python -m cubeplex.cli admin adapter-credential \
  --database cubeplex --org-slug acme --name writer
```

The command prints only the new `cred-…` reference. Agent Center manages keys on the connection page and ignores legacy YAML references. Creating the same name again fails. To rotate the token in place, replace `cred-example` below with the existing reference. For non-interactive use, redirect one token from a protected file or a secret manager with `--token-stdin` and disable the container TTY.

```bash
docker compose exec -T backend python -m cubeplex.cli admin adapter-credential \
  --database cubeplex --org-slug acme --rotate cred-example --token-stdin < /run/secrets/writer
```

On Kubernetes, run the same `python -m cubeplex.cli` command with `kubectl exec -it POD -c backend --` for the prompt or `kubectl exec -i POD -c backend --` for stdin. Omit the `Bearer ` prefix. Keep tokens out of arguments, YAML and logs. Rotation accepts only an `agent_adapter` entry in the named organization and affects every binding using that reference.

The command must be able to decrypt the current token before replacing it. If you are also rotating vault keys, deploy the new key first in the comma-separated list and keep the old key available on the API and all workers until every affected entry has been re-encrypted.

### Isolated deployments

1. Mirror or preload the exact application, infrastructure, sandbox and optional parser images, model weights and any files fetched at startup. Provide internal DNS, storage and a dedicated Redis broker separate from the live event cache.
2. Use internal model endpoints for CubePlex and for Dify, Hermes and A2A services themselves. Check auxiliary models, embeddings, knowledge sources, tools, plugins and workflow nodes. Remove public fallbacks and disable unused integrations on every service.
3. Set `mcp.icons.fetch_remote` and `mcp.icons.allow_remote` to `false`. Disable MCP outbound requests with `mcp.outbound_policy: disabled` or use `allowlist_only` for approved internal hosts. Build the frontend with `NEXT_PUBLIC_MCP_ALLOW_REMOTE_ICONS=false`. A runtime variable cannot change the compiled browser bundle. The frontend Dockerfile already sets `NEXT_TELEMETRY_DISABLED=1`.
4. Set `tracing.enabled: false`, omit the Compose Tempo overlay or set Helm `tempo.enabled: false`, and remove external telemetry exporters. Check each connected service's own telemetry settings.
5. Block public egress for the application, workers, sandboxes and remote services at the network boundary. Verify a draft, one delegated task and its result with internet access blocked. Check denied traffic and browser requests for unexpected dependencies. Model URL restrictions alone cannot isolate tools or other services.

### Private CA certificates

For a private model, configure the [provider and model presets](./overview.md#llm-provider-configuration) with the internal API base, the served model ID and internal fallbacks only. The URL list below restricts requests to existing providers. It does not register a model. Use the same base URL, including the port and path, in both places.

Add these fields under `production` in the Compose local YAML or under `backend.configOverrides` in Helm.

```yaml
multi_agent:
  allowed_model_base_urls: ["https://model.intra:8443/v1"]
  ca_file: /etc/cubeplex/intranet-ca.pem
```

Mount the public CA certificates in PEM format read-only at that path in the API, dispatcher and both worker pools, then restart them. Keep private keys off these hosts. You can also set `CUBEPLEX_MULTI_AGENT__CA_FILE` to the path inside each container. Use HTTPS URLs whose hostnames match the server certificates.

- Set `CUBEPLEX_MULTI_AGENT__TRUSTED_ENDPOINTS` on the API and workers to a JSON array of exact base URLs, for example `["http://127.0.0.1:9999/","http://127.0.0.1:8642","https://dify.example.com/v1"]`. The default is `[]`. Each exception matches only the configured scheme, host, port and base path. Only literal `127.0.0.1` can use loopback. Public services require HTTPS. Check that the service runs in the same network namespace before allowing loopback. HTTP sends data and keys in clear text. Checks and calls reject redirects and validate DNS results. For an anonymous outbound A2A service, leave the key blank on creation. Checks and calls omit the Authorization header. Dify and Hermes require a key.
- `ca_file` adds trust to the normal HTTP client roots for Dify, Hermes and outbound A2A. It also applies to native multi-agent calls, summaries and draft tests when `allowed_model_base_urls` is set. Single-agent chats, model discovery and general provider checks keep their own trust settings.
- The clients still verify the certificate chain and hostname, ignore environment proxies and refuse redirects. An unreadable or invalid bundle blocks the affected clients before they send requests. Omit the setting to use normal trust. No connection retries over plain HTTP follow a TLS failure.
- In an isolated test environment, run `uv run pytest tests/e2e/test_multi_agent_tls.py --no-cov` from `backend/` to check the client paths with a temporary CA and loopback HTTPS endpoints. Then use a draft preview and an authorized external task to check the actual internal endpoints.

### Slow models on a private network

Set the same values on the API, dispatcher and both worker pools, then restart them. In this example a local model can be silent for up to 660 seconds and each attempt has a 20-minute budget.

```bash
export CUBEPLEX_MULTI_AGENT__ALLOWED_MODEL_BASE_URLS='["http://model.intra:8080/v1"]'
export CUBEPLEX_MULTI_AGENT__MODEL_READ_TIMEOUT_SECONDS=660
export CUBEPLEX_MULTI_AGENT__ATTEMPT_TIMEOUT_SECONDS=1200
```

Compose passes these three variables and `CUBEPLEX_MULTI_AGENT__CA_FILE` to all four services. Unset a variable to retain the mounted YAML or application default. Avoid empty strings. After changes, use the same Compose files with `up -d --force-recreate --no-deps --pull never backend dispatcher interactive worker`. In Helm, set the variables in `backend.env` or use the corresponding fields in `backend.configOverrides.multi_agent`. Environment variables take priority.

Compose defaults `WORKER_STOP_GRACE_SECONDS` to 1320 seconds. Set it to at least the attempt timeout plus 60 seconds for Celery cleanup. With a shorter deadline, the dispatcher and workers refuse to start and report the minimum in seconds. Helm uses the largest of `workers.terminationGracePeriodSeconds`, 960 seconds and the attempt timeout plus 120 seconds.

- The read timeout defaults to 600 seconds. It covers the wait for the first bytes and each gap between reads from an OpenAI-compatible endpoint. Changing it alone keeps the existing model selection and retries.
- The attempt timeout defaults to 900 seconds from admission. It includes queue time, model turns, tools and approval waits. A blocked task gets a fresh budget when its start dependencies are satisfied. Explicit retries create new attempts. Renewing the database lease never extends the deadline. The Celery prefork hard limit adds 60 seconds for cleanup. Redis visibility is twice that hard limit.
- Set the URL list to restrict native worker calls, summaries and draft previews to explicit OpenAI Chat Completions or Responses base URLs. Include every primary and fallback, with the exact path. A trailing slash is optional. An empty list blocks all models. Omitting the list keeps normal provider behavior. Single-agent conversations and external adapter HTTP settings are unchanged. Enforce network isolation separately.
- With the list set, the client ignores environment proxies, refuses redirects and disables SDK retries. Only a rate limit, unknown model or context length rejection can select another listed model.

Draft previews and background summaries release their database connection before inference. A preview closes the upstream connection if the caller disconnects. The model server may continue computing after a timeout or disconnect. Check its status and any effects before requesting a retry.

When the URL list is set, use one completion ID and one choice (index 0) per Chat Completions stream. For Responses, send each output item in order, with matching IDs and complete JSON object arguments for function calls. Finish with `response.completed`, status `completed` and the matching output. A disconnect or `response.incomplete` fails the attempt and prevents tool execution.

For Chat Completions, send reasoning in `reasoning_content` or `reasoning`. Multi-agent checkpoints can retain private reasoning for model replay. Public message history, bootstrap, SSE and results omit it. With the URL list set, the worker also removes inline `<think>…</think>` blocks across chunks. Send a complete tool ID and function name in the first delta for each index. Argument fragments must form a JSON object. Truncated replies, unfinished reasoning and malformed calls fail the attempt.

To check the transport without model weights, use an isolated test database, Redis and dedicated broker. With the timeouts above, run the following under `backend/`. The loopback server waits 604 seconds before the first token or between chunks and 604 plus 302 seconds across a two-turn delegation. Use `0.2` for a quick protocol check.

```bash
WORKER_MODEL_PROBE_SECONDS=604 uv run pytest -s tests/e2e/test_worker_model_protocol.py --no-cov
```

To exercise discovery, delegation, result reading and a separate summary through the API, run the following in the same isolated environment. A local HTTP server delays each streamed model reply by 0.5 seconds. The test starts a Celery worker and waits through the configured batch window. It checks that disabling the specialist during generation stops publication, while a summary already delivered remains available.

```bash
SUPERVISOR_MODEL_PROBE_SECONDS=0.5 uv run pytest -s tests/e2e/test_supervisor_model_protocol.py --no-cov
```

#### Draft tests through the web frontend

`POST /api/v1/ws/{ws}/agents/{id}/test` returns a single JSON answer after generation. The Next.js proxy waits up to 1,260 seconds for the complete response, including time before the first token. This limit applies only to draft tests. The model read timeout above applies to each gap between reads.

Set `CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS` in the frontend environment or Compose `.env`, or set `frontend.agentPreviewTimeoutSeconds` in Helm. Use a whole number from 1 to 3,600. Invalid values fall back to 1,260. Recreate the frontend to apply changes. Allow more time on the client, ingress and any other reverse proxy along this path. A shorter idle timeout can close the connection before any JSON arrives.

The frontend cancels the upstream request when the client disconnects or the limit expires. It returns HTTP 504 on timeout and never retries the POST or follows redirects.

### Monitor and drain workers

Run `python -m cubeplex.workers.monitor` inside the dispatcher. Each JSON snapshot lists responding workers and their queues, plus database counts per queue. A nonzero exit signals no reply, queued work without a consumer, overdue pickup, an expired lease, a run awaiting reconciliation, an unresolved external effect after execution (`external_unknown`), or a probe failure. A busy development worker can miss the three-second reply window. Confirm repeated failures against dispatcher readiness and the database.

Watch `pending` and `in_transit` for backlog. `expired_deliveries` includes cancelled deliveries. `failure_rate` is failed attempts divided by all completed and failed attempts retained in the database. Check logs for `worker_redelivery`, `worker_rejected` (including duplicate deliveries), `worker_claim` (queue and dispatch-to-claim milliseconds), `worker_model` (context ready to first text), `worker_usage` (input and cache tokens), `summary`, `external_call` and `sandbox_create`. Redis gives maintenance summaries the lowest priority when jobs are queued together.

After disabling admission, keep consumers running until `queued`, `active`, `waiting`, `pending`, `in_transit` and `reconciling` reach zero. Resolve uncertain external effects before retrying. Check the retained conversation after restarting the previous compatible image.

For an isolated rehearsal from `backend/`, configure a dedicated test database and Redis broker and run `WORKER_PROBE_TURNS=20 uv run pytest -s tests/e2e/test_worker_latency.py --no-cov` without a separate dispatcher. The test starts five workers, holds four children busy with six queued, stores 1,000 internal messages and checks cancellation after disabling admission. It reports P95 request-to-visible-snapshot time with a substitute model and a separate busy-supervisor sample. Use the nightly real-model run to assess the 20% first-text target.

### Upgrade and drain asynchronous tool jobs

1. Back up PostgreSQL and vault keys. Keep `tool_jobs.enabled` false (the default). Run `alembic upgrade head` from the new backend and verify `SELECT version FROM cubepi_schema_version;` returns 5. Check that the installed CubeLoop supports `HostWait` and `ResumeExecutionRequest`. Schema v5 alone does not prove this.
2. Upgrade the dispatcher and recovery processes first, then the API and Workers. Keep older Workers on their original queues. Only compatible Workers may subscribe to `host.interactive` and `host.agent`. Run `python -m cubeplex.workers.monitor` in the dispatcher and check both queues have consumers. Finish replacing old dispatchers before enabling submissions.
3. Set `CUBEPLEX_TOOL_JOBS__ENABLED=true` on the compatible deployment and restart its processes. Pilot one job and verify a single receipt, a suspended run and result delivery to the same caller. The host queues share capacity with their corresponding original queues.
4. To roll back, set `CUBEPLEX_TOOL_JOBS__ENABLED=false` everywhere and gracefully replace all processes still admitting submissions. This blocks new job submissions and receipt attachments. Ordinary tools remain available. Keep the compatible API, dispatcher, Workers, callback settings, vault keys and checkpoint storage available for accepted work. A write already sent may still complete.
5. Run `python -m cubeplex.workers.monitor --jobs` inside the dispatcher. This read-only report spans all workspaces. Restrict access. Compare snapshots by `job_id` and `attempt_id`. Check `resume_pending`, pending delivery age from `event_at`, and `monitor_expired` or `worker_expired` for stalled recovery. Check consumers and dispatcher health before intervening. For `manual_review` rows, compare the original receipt and provider audit records. Never repeat an uncertain submission. Keep compatible processes until the report is empty and queues have drained. If work cannot finish, retain the inventory and compatible stack for reconciliation. Do not downgrade storage or replay broker messages.

### Task controls and messages

Read `GET /api/v1/ws/{ws}/tasks/{task_id}` for the current attempt, goal revision, status and available result. Append the paths below to that URL. Send JSON bodies for POST requests.

| Method and path | Fields and behavior |
| --- | --- |
| POST `/delegate` | Supply `client_message_id`, `content` and `agent_id`. The child gets a separate instance. Up to three levels of children are allowed. Optional arrays of existing task IDs in the same tree, `start_after` and `submit_after`, gate execution and result submission respectively. |
| POST `/cancel` or `/retry` | Supply `attempt_id` and `goal_revision`. Cancellation covers descendants. Stopping generation alone leaves delegated work running. A failed task can be retried up to three times using its pinned role version. |
| POST `/revise` | Send `attempt_id`, `goal_revision` and new `content` for unfinished work. This advances the revision and replaces the attempt. For completed work, send a follow-up message. |
| POST `/subscribe` | Set `source_task_id` and optionally `topic` and `after`. The default cursor is zero. Use the topic `result` for completed work. |
| POST `/publish`, `/request` or `/reply` | Supply `client_message_id`, `content` and optionally a timestamp with time zone in `expires_at`. Also supply `topic` for publication, `recipient_task_id` for a direct request or `request_id` for its one reply. Direct messages need no subscription. |
| GET `/messages?after=0` | Read up to 100 authorized inbox entries. Pass the last `sequence` as `after` to continue. After subscribing, reread from that subscription's `after` (default 0) and deduplicate by `message_id`. Backfilled entries keep their original publication sequence and can appear before your saved cursor. Multiple matching subscriptions produce one entry. Inbox messages alone do not restart failed tasks. |

Once a worker reads a task message or result, later model calls, tool actions, checkpoints and output depend on continued access to that evidence. Revoking access, changing the source goal or expiring the message stops the affected work. This does not recall answers already delivered or stop work that never read the material.

After an authorized recipient finishes, subscribed updates can start a linked follow-up on the same instance. Updates wait up to 60 seconds for batching, capped at half the attempt timeout rounded down to whole seconds. This time counts toward the deadline. For example, a 30-second attempt waits 15 seconds. A direct request or reply makes the batch eligible immediately. The dispatcher retries deferred deliveries when capacity returns. The worker checks access and expiration again before reading. Automatic results do not trigger another automatic turn. The original task keeps its result. Specialists need `read_task_inbox` in both their published version and current policy. External and inbound A2A tasks require a new explicit request. Inbox deliveries never authorize another adapter call.

## Sandbox

Controls agent tool execution. See the [sandbox guide](../guides/conversations/sandboxes.md)
for the user-facing behaviour and each deployment guide for wiring it up.

```yaml
sandbox:
  enabled: true
  provider: "opensandbox" # "opensandbox" | "cubepod" | "local"
  domain: "…"             # OpenSandbox API host:port (no scheme)
  image: "ghcr.io/cubeplexai/cubeplex-sandbox:v0.11.0"
  api_key: "…"
  command_default_timeout_seconds: 3600 # default for the new managed-task reservation layer
  use_server_proxy: false # true when the backend can't reach sandbox pods/ports directly
  secure_access: false    # required for docker-runtime OpenSandbox
  ttl: 1800               # idle seconds before cleanup
  ready_timeout: 300      # wait for a sandbox to become ready (covers a cold pull)
  run_user: "cubeplex"    # agent shell identity inside the container
  run_uid: 1000           # guest execution UID inside the container (null = root)
  run_gid: 1000
  resource:
    cpu: "2"
    memory: "4Gi"
```

When using the CubePod provider (`sandbox.provider: "cubepod"`), configure
`sandbox.cubepod` instead of the OpenSandbox keys (`domain`, `image`, `api_key`,
`use_server_proxy`, `secure_access`); shared settings (`ttl`, `pause_on_idle`,
`idle_ttl_seconds`, `paused_ttl_seconds`, `ready_timeout`,
`command_default_timeout_seconds`, `run_user` / `run_uid` / `run_gid`,
`resource`) still apply:

```yaml
sandbox:
  enabled: true
  provider: "cubepod"
  cubepod:
    base_url: "http://cubepod-gateway:8080"
    api_key: ""                                 # optional Bearer token
    default_template: "cubeplex-ubuntu24-desktop"
    warm_pool: ""                               # optional PodWarmPool name
```

| Key | Default | Notes |
|---|---|---|
| `sandbox.enabled` | `true` | Required. The backend refuses to start if it is not `true`. |
| `sandbox.provider` | `cubepod` (deploy) / `opensandbox` (`config.yaml`) | Sandbox runtime provider: `cubepod`, `opensandbox`, or `local` (`local` is for local dev/testing only without container isolation). Helm `values.yaml` and Docker Compose example configs default to `cubepod`. Environment override: `CUBEPLEX_SANDBOX__PROVIDER`. |
| `sandbox.domain` / `image` / `api_key` | — | OpenSandbox only. All three are required when `sandbox.provider` is `opensandbox` (placeholder values are rejected). Environment overrides: `CUBEPLEX_SANDBOX__DOMAIN`, `CUBEPLEX_SANDBOX__IMAGE`, `CUBEPLEX_SANDBOX__API_KEY`. |
| `sandbox.use_server_proxy` | `true` | OpenSandbox only. Set `false` for direct pod access; `true` for Docker-bridge / isolated networks. |
| `sandbox.secure_access` | `false` | OpenSandbox only. Enables Kubernetes ingress-gateway signed URLs when `true`. **Must be `false`** on docker-runtime OpenSandbox. |
| `sandbox.cubepod.base_url` | `""` | CubePod gateway base URL (for example `http://cubepod-gateway:8080`). Required when `sandbox.provider` is `cubepod`. Environment override: `CUBEPLEX_SANDBOX__CUBEPOD__BASE_URL`. |
| `sandbox.cubepod.api_key` | `""` | Optional Bearer token for the CubePod gateway (placeholder values are rejected if set). Environment override: `CUBEPLEX_SANDBOX__CUBEPOD__API_KEY`. |
| `sandbox.cubepod.default_template` | `cubeplex-ubuntu24-desktop` | Default CubePod template name. Required when `sandbox.provider` is `cubepod`. Environment override: `CUBEPLEX_SANDBOX__CUBEPOD__DEFAULT_TEMPLATE`. |
| `sandbox.cubepod.warm_pool` | `""` | Optional CubePod `PodWarmPool` name used when creating sandboxes. Environment override: `CUBEPLEX_SANDBOX__CUBEPOD__WARM_POOL`. |
| `sandbox.ttl` | `1800` | Idle timeout (seconds) before a running sandbox is killed when `pause_on_idle` is `false` or the provider does not support `pause`. |
| `sandbox.pause_on_idle` | `true` | Pause idle sandboxes instead of killing them on providers that support `pause` (such as CubePod). Environment override: `CUBEPLEX_SANDBOX__PAUSE_ON_IDLE`. |
| `sandbox.idle_ttl_seconds` | `1800` | Idle duration (seconds) before `pause_on_idle` suspends a running sandbox. Environment override: `CUBEPLEX_SANDBOX__IDLE_TTL_SECONDS`. |
| `sandbox.paused_ttl_seconds` | `0` | Seconds before a paused sandbox is terminated (`<= 0` disables automatic termination so paused sandboxes keep their RootFS and `/workspace` until the sandbox, workspace, or account is deleted). Environment override: `CUBEPLEX_SANDBOX__PAUSED_TTL_SECONDS`. |
| `sandbox.ready_timeout` | `300` | Seconds to wait for a newly created sandbox to become ready (covers a cold pull). |
| `sandbox.command_default_timeout_seconds` | `3600` | Positive integer seconds, at most `2147483647` (the technical 32-bit seconds limit). The backend rejects out-of-range values, non-integers, booleans, and null at startup. Environment override: `CUBEPLEX_SANDBOX__COMMAND_DEFAULT_TIMEOUT_SECONDS`. |
| `sandbox.run_user` / `run_uid` / `run_gid` | `cubeplex` / `1000` / `1000` | Agent commands and uploaded files run as this user. Match the sandbox image. Set `run_uid` to `null` to keep the previous root default. Browser stack still starts as root. |
| `sandbox.resource.cpu` / `memory` | `2` / `4Gi` | Per-sandbox limits. |

The background-task reservation layer uses `command_default_timeout_seconds` when
an execute task omits `timeout_seconds`. An explicit positive timeout takes
precedence and may exceed one hour, up to the same technical limit. Oversized values
are rejected, not truncated or treated as unlimited. The absolute deadline is stored once;
configuration changes do not extend existing reservations. Disabling completion
notifications does not remove the deadline. Monitor deadlines, persistent monitors,
HTTP timeouts, sandbox TTL, and the foreground waiting budget are separate settings.

This is the storage/reservation foundation of the lifecycle rollout. The existing
agent execute path and coordinator have not switched to it yet; adding this setting
does not by itself change their behavior or enable conversation-owned background
execution. Existing command records are not assigned a guessed deadline.

## Streaming

```yaml
streaming:
  run_event_ttl_seconds: 43200   # 12h — how long a run's events are replayable
  run_stream_block_ms: 5000      # SSE heartbeat cadence; must be < redis socket timeout
  run_stream_max_events: 1000000 # DoS safety cap (trimming = silent replay loss)
```

`run_event_ttl_seconds` doubles as the upper bound on how long an in-flight run
can stay active — raise it for very long agent runs.

## Conversation context compaction

```yaml
compaction:
  enabled: true
  threshold_ratio: 0.7           # compact at context_window * ratio
  keep_tail_tokens: 8000         # recent tokens kept verbatim
  max_summary_tokens: null       # null = cubeloop dynamic budget
  fallback_context_window: 128000
```

## Conversation search

Hybrid lexical + vector search over past conversations.

```yaml
search:
  enabled: true
  lexical:
    backend: "pgroonga"          # pgroonga | pg_bigm
  embedding:
    enabled: false               # lexical-only until you turn this on
    base_url: "https://api.openai.com/v1"
    api_key: ""                  # via CUBEPLEX_SEARCH__EMBEDDING__API_KEY
    model: "text-embedding-3-small"
    vector_dim: 1024
```

Lexical search works out of the box. Vector search stays off until you set
`embedding.enabled: true` and supply an OpenAI-compatible `/v1/embeddings`
endpoint. `vector_dim` is frozen at migration time — changing it later needs a
table rebuild.

## File parsing (docling)

```yaml
parsers:
  docling_serve:
    base_url: "http://docling-serve-cpu:5001"
    api_key: ""
    timeout_sync_seconds: 30
    async_threshold_mb: 3
```

The `read` tool converts PDF / office documents to markdown via a
docling-serve instance. Optional — see each guide's docling section for
deploying one.

## Attachments

```yaml
attachments:
  max_file_bytes: 52428800            # 50 MiB per file
  max_per_message: 10
  max_per_conversation_bytes: 524288000  # 500 MiB
  allowed_mime_types: [ image/png, application/pdf, … ]
```

Governs uploads. `allowed_mime_types` is an allow-list (images, PDF, office
docs, text, archives by default); `thumbnail` / `view_images` control how
images are down-scaled for the model.

## Email & social login

```yaml
email:
  backend: "log"          # log | smtp
  from_address: "noreply@cubeplex.local"
  smtp_host: "…"
  smtp_port: 587
  smtp_user: "…"          # via env / secrets
  smtp_password: "…"
social_login:
  google:
    enabled: false
    client_id: "…"        # via env / secrets
    client_secret: "…"
```

`email.backend: log` just prints emails to stdout (dev). Set `smtp` and fill
credentials (via env or the secrets file) to send verification / password-reset
mail for real. Google login is off until you enable it and supply OAuth
credentials.

## Memory

```yaml
memory:
  short_term_enabled: true
  long_term_enabled: false
```

Conversation memory. Short-term (in-conversation working memory) is on by
default; long-term (cross-conversation recall) is off until you turn it on.

## MCP tools

```yaml
mcp:
  outbound_policy: "public_and_allowlist"
  allowed_schemes: ["https"]
  allowed_hosts: []
  allowed_cidrs: []
  progressive_disclosure:
    enabled: "auto"        # auto | on | off
    threshold_pct: 10.0    # collapse when deferrable schemas ≥ this % of context
    min_servers: 2
  icons:
    allow_remote: true     # UI may render remote https icons
    fetch_remote: true     # discovery may outbound-fetch icons → data: cache
    fetch_timeout_ms: 2500
    max_bytes: 262144      # 256 KiB per icon
```

| Key | Default | Notes |
|---|---|---|
| `mcp.progressive_disclosure.enabled` | `auto` | Collapses deferrable tool schemas when they crowd the context; `auto` decides per the threshold below. |
| `mcp.progressive_disclosure.threshold_pct` | `10.0` | Collapse once deferrable schemas exceed this share of the context window. |
| `mcp.icons.fetch_remote` | `true` | Set **both** icon flags `false` on air-gapped deploys; catalog brand icons still render from bundled assets. |
| `mcp.outbound_policy` | `public_and_allowlist` | Controls backend requests made for MCP connectors. `public_and_allowlist` permits public targets and targets in the explicit allowlists; `public_only`, `allowlist_only`, `disabled`, and `unrestricted` are also available. |
| `mcp.allowed_schemes` | `[https]` | Allowed URL schemes for MCP connector requests. Keep the default unless a trusted deployment needs plain HTTP. |
| `mcp.allowed_hosts` / `mcp.allowed_cidrs` | `[]` | Explicit internal MCP destinations permitted by `public_and_allowlist` or `allowlist_only`. `allowed_cidrs` accepts IPv4 and IPv6 CIDR notation, such as `10.20.0.0/16`, `10.20.1.4/32`, or `fd00:1234::/64`; use `allowed_hosts` for DNS names. |

Connectors themselves are managed in the DB-backed catalog, not here.

## Skills

```yaml
skills:
  cache_root: "skills_cache"            # local extraction cache
  preinstalled_dir: "skills/preinstalled"
registry:
  skills_sh:
    github_token: ""     # optional — raises the GitHub API rate limit 60 → 5000/h
```

`preinstalled_dir` is seeded into the global skills catalog on boot. Set
`registry.skills_sh.github_token` (via env / secrets) if skill discovery hits
GitHub rate limits.

## Image generation

```yaml
image_generation:
  enabled: false
  api: "openai-images"
  model: "gpt-image-2"
  api_key: null          # via CUBEPLEX_IMAGE_GENERATION__API_KEY
  base_url: null
```

Powers the `generate_image` tool (sandbox-gated). Off until you enable it and
supply an `api_key`.

## Tracing

```yaml
tracing:
  enabled: false
  directory: "./cubeloop-traces"
  record_content: false  # true captures full prompts/responses/tool I/O (larger, sensitive)
  jsonl:
    enabled: true        # local-dev JSONL; Helm/Compose set false
  otlp:
    endpoint: null       # e.g. http://localhost:4318/v1/traces to ship spans
    headers: null
  tempo:
    query_endpoint: null # enables the admin trace viewer when set
```

Writes per-run cubeloop spans to disk when JSONL is on, and optionally ships
them to an OTLP collector (Grafana Tempo, etc.). Helm and Compose fill
`otlp.endpoint` and `tempo.query_endpoint` when bundled Tempo is on, and set
`jsonl.enabled: false` so the backend writable layer is not filled.
`query_endpoint` null still means admin traces 503. `record_content: true` is
powerful for debugging but captures potentially sensitive prompt/tool data.

## Logging

```yaml
logging:
  third_party_level: "WARNING"   # caps noisy botocore/httpcore/… loggers
  verbose_modules: []            # re-enable DEBUG for specific logger names
  access_log: true               # one line per HTTP request
```

Set `access_log: false` behind a proxy that already logs requests. Add partial
logger names to `verbose_modules` to selectively re-enable DEBUG.

During shutdown, HTTP requests and SSE streams that exceed
`api.transport_shutdown_timeout_seconds` are cancelled by Uvicorn. Its ASGI
exception report is logged at INFO without a traceback only when the exception
is `CancelledError` with the exact reason
`Task cancelled, timeout graceful shutdown exceeded`. Other cancellations and
application exceptions keep their original level and traceback. Uvicorn's
timeout summary (`Cancel N running task(s), timeout graceful shutdown exceeded`)
remains ERROR so forced transport shutdown stays visible. This changes logging
only; cancellation still propagates and agent run drain is unchanged.

## Lifecycle

```yaml
lifecycle:
  graceful_drain_timeout_seconds: 3600   # max wait for in-flight runs on shutdown
  stale_run_threshold_seconds: 180
```

`graceful_drain_timeout_seconds` bounds how long the backend waits for active
agent runs to finish before shutting down — align it with your longest expected
run. The orchestrator's termination grace period must also include the shorter
HTTP transport timeout and final resource cleanup.

## Egress secret-injection listener

```yaml
egress_exchange:
  auth:
    mode: mtls           # mtls (production) | dev (shared secret, dev/test only)
  listener:
    enabled: false       # the egress bundle turns this on
    port: 8443
    certfile: ""
    keyfile: ""
    ca_certs: ""
```

The backend side of the [egress secret-injection](./kubernetes.md#410-egress-secret-injection-optional)
feature. Left off unless you deploy the egress bundle, which sets the listener
and its mTLS material for you.

## Next steps

- [Docker Compose install guide](./docker-compose.md)
- [Kubernetes install guide](./kubernetes.md)
- [LLM provider configuration](./overview.md#llm-provider-configuration)
