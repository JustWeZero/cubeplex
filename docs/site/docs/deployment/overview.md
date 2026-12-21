---
sidebar_position: 1
title: Overview
---

# Deployment Overview

CubePlex can be self-hosted on your own infrastructure. Both deployment
modes below run the **same backend and frontend container images** — only
the orchestration differs.

## Choose a deployment target

| | Docker Compose | Kubernetes (Helm) |
|---|---|---|
| Best for | A single host — quick self-hosted setup, small teams, internal demos | Multi-node clusters, production-scale, autoscaling |
| Orchestration | `docker compose up -d` | `helm upgrade --install` |
| Infra included | Postgres, Redis, rustfs, Tempo (plus optional OpenSandbox service) | Postgres, Redis, rustfs, Tempo (plus optional OpenSandbox subchart) |
| Guide | [Docker Compose install guide](./docker-compose.md) | [Kubernetes install guide](./kubernetes.md) |

If you're not sure, start with Docker Compose — it's the simpler setup and
covers everything except horizontal scaling across multiple machines.

## Agent sandbox

CubePlex runs agent tool calls (bash, file read/write, …) inside an isolated
sandbox. Both the Helm chart and Docker Compose example configs default
`sandbox.provider` to **[CubePod](https://github.com/cubeplexai/cubepod)**
(connecting to an external CubePod gateway via `sandbox.cubepod.base_url`), and
also support [OpenSandbox](https://github.com/alibaba/OpenSandbox) (via the
optional bundled service/subchart or an external endpoint). Sandbox images
default to GHCR (`ghcr.io/cubeplexai/cubeplex-sandbox`) and Docker Hub
(`opensandbox/*` when using OpenSandbox); mainland-China mirrors are noted
inline in each guide.

## LLM provider configuration

Both deployment modes configure LLM providers the same way, as a block under
`llm` in the backend's secret configuration. This reference applies whether
you're editing `config.production.secrets.yaml` (Docker Compose) or
`values.local.yaml` (Kubernetes) — each guide links back here instead of
repeating it.

The most portable way to configure a provider is to point at any
**OpenAI-compatible** (`api: openai-completions`) or **Anthropic-compatible**
(`api: anthropic-messages`) endpoint. This covers OpenAI, Anthropic, Azure
OpenAI, most cloud vendors, and self-hosted gateways (vLLM, LiteLLM, Ollama,
…) — you supply `base_url`, `api_key`, and the models the endpoint exposes.

```yaml
llm:
  # A default preset is REQUIRED. The backend seeds it from model_presets at
  # startup and resolves every chat message through it — without one the backend
  # still boots but chat fails at runtime with NoDefaultPresetError (HTTP 500).
  # Each tier's primary / fallbacks is "<provider_name>/<model_id>"; the
  # provider_name must appear under providers below.
  model_presets:
    tiers:
      lite:  { enabled: true,  primary: "openai/gpt-5.6-terra", fallbacks: ["anthropic/claude-opus-4.8"] }
      flash: { enabled: true,  primary: "openai/gpt-5.6-terra", fallbacks: ["anthropic/claude-opus-4.8"] }
      pro:   { enabled: true,  primary: "openai/gpt-5.6-terra", fallbacks: ["anthropic/claude-opus-4.8"] }
      max:   { enabled: false, primary: null, fallbacks: [] }
    default_preset: pro
  providers:
    # Any OpenAI-compatible chat-completions endpoint.
    openai:
      base_url: "https://api.openai.com/v1"   # includes /v1
      api_key: "sk-..."
      api: "openai-completions"
      models:
        - id: "gpt-5.6-terra"
          name: "GPT-5.6 Terra"
          input: ["text", "image"]
          context_window: 128000
          max_tokens: 16384

    # Any Anthropic-compatible Messages endpoint.
    anthropic:
      base_url: "https://api.anthropic.com"   # host root, no /v1
      api_key: "sk-ant-..."
      api: "anthropic-messages"
      models:
        - id: "claude-opus-4.8"
          name: "Claude Opus 4.8"
          reasoning: true
          input: ["text", "image"]
          context_window: 200000
          max_tokens: 64000
```

- `model_presets.tiers` defines the selectable model tiers (`lite` / `flash` /
  `pro` / `max`); `default_preset` picks which tier serves requests that don't
  ask for a specific one. At least one tier must be enabled. Each `primary` /
  `fallbacks` entry is `"<provider_name>/<model_id>"`; the `provider_name` must
  appear under `providers`, and fallbacks are tried in order if `primary` fails.
  Tiers you don't need can stay `enabled: false`.
- Each provider declares `base_url`, `api_key`, `api`
  (`openai-completions` | `anthropic-messages` | `openai-responses`), and at
  least one entry in `models`. `base_url` follows each SDK's convention —
  OpenAI-style includes `/v1`, Anthropic-style is the host root.
- Set `reasoning: true` only for reasoning models; `input` lists the
  modalities the model accepts (`text`, `image`).

Minimal viable configuration (one provider, one model):

```yaml
llm:
  model_presets:
    tiers:
      pro: { enabled: true, primary: "openai/gpt-5.6-terra", fallbacks: [] }
    default_preset: pro
  providers:
    openai:
      base_url: "https://api.openai.com/v1"
      api_key: "sk-..."
      api: "openai-completions"
      models:
        - id: "gpt-5.6-terra"
          name: "GPT-5.6 Terra"
          input: ["text", "image"]
          context_window: 128000
          max_tokens: 16384
```

### Shortcut: built-in vendor presets

For a known vendor you can skip `base_url` / `api` / `models` and reference a
built-in `preset` instead — it fills in the endpoint and model list for you:

```yaml
llm:
  model_presets:
    tiers:
      pro: { enabled: true, primary: "deepseek/deepseek-flash", fallbacks: [] }
    default_preset: pro
  providers:
    deepseek:
      preset: "deepseek/cn/anthropic-messages"
      api_key: "sk-..."
```

Preset keys are `vendor/region/protocol[/plan]` and live in
`backend/cubeplex/llm/catalog/data/vendors.yaml` (deepseek / aliyun /
volcengine / moonshot / zhipu / minimax / openrouter / anthropic / openai, and
more).

## Required secrets

Every deployment needs three auth secrets, regardless of mode:

| Secret | Purpose | Generate with |
|---|---|---|
| `jwt_secret` | Signs and verifies user session JWTs | `openssl rand -hex 32` |
| `csrf_secret` | CSRF double-submit cookie | `openssl rand -hex 32` |
| `vault_key` | Fernet key encrypting the MCP / credentials vault | `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` |

All three are required. The backend refuses to start outside tests if either
signing secret is empty, fewer than 32 characters, or a known placeholder such
as `REPLACE_ME`, `USE ENV`, or `CHANGE_ME…`. Helm also rejects those
placeholders during installation.

## Upgrading artifact object keys

Releases that switch artifact storage from
`artifacts/{conversation_id}/{artifact_id}/...` to
`artifacts/{artifact_id}/...` keep reading the owner-conversation legacy key
while migration is in progress. Use this rollout order:

1. Deploy the new backend so both canonical and legacy reads are available.
2. Run `python scripts/dev/migrate_artifact_object_keys.py` inside a backend
   container. The command is idempotent and retains legacy objects by default.
3. Verify artifact download, preview, sharing, and skill publication.
4. Optionally rerun the command with `--delete-source` to remove copied legacy
   objects.

Objects historically written below a conversation other than the artifact's
owner are not discovered automatically and require manual recovery.

## Metrics

The backend serves Prometheus text at `GET /metrics` without application
authentication. Scrape each backend instance separately. The endpoint has no
tenant, user, conversation, run, model, or raw tool names in its labels.
Counters reset when a backend process restarts; billing records remain the
source of truth for historical usage.

| Metric | Meaning |
|---|---|
| `cubeplex_http_requests_total` | Completed HTTP requests by route template, method, and status. SSE requests count when the stream closes. |
| `cubeplex_http_request_duration_seconds` | Completed non-SSE HTTP request duration. Health probes and `/metrics` are excluded. |
| `cubeplex_http_requests_in_flight` | HTTP requests currently being served, including SSE streams. |
| `cubeplex_sse_connections_active`, `cubeplex_sse_connections_opened_total` | Open SSE streams and streams opened since process start. |
| `cubeplex_agent_run_attempts_active`, `cubeplex_agent_run_attempts_started_total` | Worker tasks executing or cleaning up, and tasks scheduled by trigger and phase. A HITL pause has no active worker. |
| `cubeplex_agent_run_attempt_duration_seconds` | Worker task duration including cleanup; time waiting for a HITL answer is excluded. |
| `cubeplex_agent_runs_finished_total` | Durable terminal outcomes recorded by this process: `completed`, `cancelled`, `errored`, `failed`. |
| `cubeplex_agent_hitl_pauses_total` | Run attempts that reached a HITL pause. |
| `cubeplex_llm_calls_total`, `cubeplex_llm_tokens_total` | Committed LLM billing events and their token usage. Call outcomes are `success` and `fallback_failed`. |
| `cubeplex_tool_calls_total` | Completed tool calls by fixed category and success/error outcome. |

The Prometheus Python client also exports `process_cpu_seconds_total`,
`process_resident_memory_bytes`, and `process_open_fds`. Use host/container
exporters for machine and container resources, and separate Postgres/Redis
exporters for those services.

For scrape setup, see the [Docker Compose](./docker-compose.md#prometheus-metrics)
and [Kubernetes](./kubernetes.md) guides.

## Next steps

- [Docker Compose install guide](./docker-compose.md)
- [Kubernetes install guide](./kubernetes.md)

## Upgrade an existing Agent Center installation

Rehearse with synthetic or sanitized data in isolation. Pause new dispatches and drain consumers. Record the image digests, source revision and first read-only report below for each organization. Before the schema upgrade, back up PostgreSQL, object storage, sandbox volumes and vault recovery material separately. Restore into another isolated environment and verify counts, files and decryption. Keep the backup for rollback. Never reset a live database or register a replacement owner.

Run from `backend` with the target version and vault configuration. Use database IDs for the organization, active owner or administrator, workspace and approved verified provider and model. Run the schema upgrade once across all organizations.

```bash
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG"
uv run alembic upgrade head
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG" --apply --admin "$ADMIN"
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG" --apply --admin "$ADMIN" \
  --workspace "$WS" --provider "$PROVIDER" --model "$MODEL" --batch 100
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG"
```

The first write creates a public workspace with one designated administrator. Other members join as ordinary members. Private memberships stay intact. For administrator recovery use `cubeplex admin grant-admin EMAIL --org-slug SLUG`. Verify identity and record approval and action separately for owner recovery.

Repeat the workspace command for each entry in `remaining` until empty. Each transaction binds up to 100 unbound multi-agent conversations. Reruns skip completed rows. Review missing models or conflicting defaults. The imported assistant inherits the workspace persona and filters private Workers per member. Ordinary conversations stay unbound. Compare task counts, attempt states and existing roles against the first report.

Keep operations in `review` paused until you verify remote outcomes, targets and credentials. Preserve uncertain records without retrying. Register connections, credentials, roles and grants in the admin UI. An empty legacy external allowlist means nobody. Remove old YAML bindings from deployment after verification. Later connection edits take effect without restarting.

Start the API and consumers on the same version with dispatch paused. Repeat the read-only checks. Run a pilot task and verify rejection for an unauthorized user before restoring traffic. Reproduce the migration in an isolated test worktree with `uv run pytest tests/e2e/test_agent_upgrade.py --no-cov`. Developer seeding is opt-in after setup.

## Rehearse rollback before opening traffic

Keep separate records for a fresh install and an upgrade. In an isolated test worktree run the following from `backend`.

```bash
uv run pytest tests/e2e/test_initial_setup.py::test_installation \
  tests/e2e/test_initial_setup.py::test_setup_key_and_rollback \
  tests/e2e/test_agent_upgrade.py \
  tests/e2e/test_external_agents.py::test_explicit_external_admission --no-cov
```

For a fresh install, force the setup transaction to fail. Confirm that no owner or setup receipt survived, then retry with the original key. Exactly one owner can succeed. If setup has committed, preserve the receipt and use account recovery.

Before upgrading an installation with standalone connections to revision `871419f91588`, run this read-only query. The migration drops both tables without converting their data. If either count is nonzero, stop, back up the database, inventory affected Workers and unresolved tasks, and plan to recreate specialists and rotate credentials before resuming.

```sql
SELECT (SELECT count(*) FROM organization_connections) AS organization_count,
       (SELECT count(*) FROM workspace_connections) AS workspace_count;
```

For an upgrade, record the following checkpoints.

1. Block release on unauthorized access, missing history, delivery to the wrong target or duplicate execution. Block new submissions at ingress and stop dispatchers and consumers across all replicas. Restrict egress while keeping status, cancellation and audit available. Verify remote cancellation separately.
2. Save the read-only report above before restoring. Each `review` row lists workspace, operation, state, task, attempt, conversation, last event cursor, remote ID and binding hash in that order. Keep the report restricted. Treat missing evidence as unresolved. Record revocations since the snapshot separately.
3. Roll back services alone only with proven schema compatibility and no tasks written in the new format. Otherwise restore PostgreSQL, object storage, sandbox volumes and vault material from one checkpoint into an isolated environment with matching service versions. Keep old and new queues separate and consumers stopped.
4. Reapply revocations and disable unverifiable credentials before permitting egress. Compare both reports with provider records and the audit trail. Reconcile each operation manually, including tasks created after the snapshot. Never replay a queue blindly. Check history, cursor continuity, unauthorized denial and one authorized pilot before reopening traffic.

Record image digests, source commit, migration revision, role aliases, masked task IDs, denials, test scope and recovery times. Mark every untested provider, model and deployment separately. A simulated endpoint cannot establish live delivery.
