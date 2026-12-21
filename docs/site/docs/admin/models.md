---
sidebar_position: 1
title: Model Management
---

# Model Management

CubePlex connects to LLM providers through API keys you configure at the organization level. Once a provider is set up and its models are enabled, workspace members can select those models in their conversations.

All model management happens at **Admin > Models** (`/admin/models`).

![Admin model provider detail with endpoint, API-key status, and exposed models](/img/admin/models-providers.png)

## Providers

A provider represents an LLM API endpoint. Each provider has:

- **Name** and **slug** — a human-readable label and a URL-safe identifier.
- **Base URL** — the API endpoint (e.g., `https://api.anthropic.com` for Anthropic).
- **Auth credentials** — typically an API key.
- **Capability descriptor** — declares what the provider supports (chat, vision, tool use, etc.).

### Add a provider from a preset

CubePlex ships with presets for common providers (Anthropic, OpenAI, and others). Presets pre-fill the base URL, discovery policy, and calling configuration. Supply the calling key, or choose no authentication for a keyless local endpoint.

1. Go to **Admin > Models**.
2. Click **Add Provider**.
3. Select a preset from the list (e.g., "Anthropic").
4. Review the endpoint and authentication, then click **Next**.
5. Click **List available models**, review field sources, select models, and import.
6. Run verification and click **Finish** to enable passing models. Vendors with static suggestions use the manual model step.

### Register DeepSeek Flash

1. In **Admin > Models**, add the DeepSeek provider. Choose OpenAI Chat Completions (`openai-completions`), check that the base URL is `https://api.deepseek.com` and enter your DeepSeek API key. The backend needs outbound HTTPS access to this service.
2. List available models. Select the exact ID `deepseek-flash`, review the settings and import it. If it is missing, check the account’s model access before continuing.
3. Run verification. Check streaming, tool calls and tool result handling. Enable the model only after verification passes. In **Agent center**, select the verified model on a SuperAgent or native Worker. Enter the API key only in the provider settings.

### Add a custom provider

Any service that exposes an OpenAI-compatible chat completions endpoint can be added as a custom provider.

1. Go to **Admin > Models**.
2. Click **Add Provider**.
3. Choose **Custom (OpenAI-compatible)**.
4. Enter a name, base URL, and API key.
5. Review the calling configuration, then click **Next** to discover models.
6. Complete missing fields or resolve conflicts, import the selection, and verify before enabling.

### Test provider connectivity

After adding a provider, click **Test Connection** to verify that CubePlex can reach the endpoint and authenticate. The test sends a lightweight request and reports success or failure with details.

## Models

Each provider exposes one or more models. After adding a provider, its available models appear in the model list.

### Per-model configuration

You can configure the following for each model:

| Setting                  | Description                                                                                                                                    |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| **Reasoning capability** | How CubePlex maps the standard reasoning control (`mode`, `effort`, `summary`) to the provider's wire format.                                   |
| **Modalities**           | Input/output capabilities — text, vision, tool use, etc.                                                                                       |
| **Cost rates**           | Per-token costs — input, output, and (where applicable) cache read / cache write — used for the [Cost Tracking](./cost-tracking.md) dashboard. |

### How models reach workspaces

Once a provider is configured and its models are enabled, those models appear in the model picker for every workspace in your organization. Workspace members select a model when starting or continuing a conversation.

## Common tasks

### Rotate an API key

1. Go to **Admin > Models** and select the provider.
2. Update the API key field with the new key.
3. Click **Save**, then **Test Connection** to confirm the new key works.

### Disable a model

If you want to stop offering a specific model to your team, disable it in the model list. Existing conversations that used the model are preserved, but users cannot select it for new messages.

### Add a self-hosted or proxy endpoint

Choose CLIProxyAPI, vLLM, or Ollama for those deployments, or a custom provider for another compatible endpoint. The base URL must be reachable from the CubePlex backend server.

### Configure reasoning for a custom endpoint

CubePlex stores one standard reasoning control for each conversation:

| Field     | Values                                       |
| --------- | -------------------------------------------- |
| `mode`    | `off`, `auto`, or `on`                                |
| `effort`  | `minimal`, `low`, `medium`, `high`, or `max` |
| `summary` | `none`, `auto`, `detailed`, or `summarized`  |

Provider presets for official OpenAI Chat Completions, OpenAI Responses, and Anthropic Messages already translate that standard shape into each API's expected payload. For a custom or proxy endpoint, add a capability descriptor that tells CubePlex which fields to write:

```json
{
  "reasoning": {
    "mode_payloads": {
      "off": { "extra_body": { "thinking": "disabled" } },
      "on": { "extra_body": { "thinking": "enabled" } }
    },
    "effort_path": "reasoning_effort",
    "effort_values": {
      "minimal": "minimal",
      "low": "low",
      "medium": "medium",
      "high": "high",
      "max": "max"
    },
    "apply_effort_when_off": false,
    "unsupported_mode_policy": "skip"
  }
}
```

Use `effort_path: "reasoning.effort"` for Responses-style nested payloads, or put provider-specific fields under `extra_body` for OpenAI-compatible gateways such as LiteLLM. If a model only supports reasoning on/off, omit `effort_path` and `effort_values`.

## Discover and import models

Choose the vendor first. CLIProxyAPI is available alongside vLLM and Ollama. Enter a base URL reachable from the CubePlex backend and the calling API key (or select no authentication for a keyless endpoint). **Next** saves the provider. A name or slug that is already in use is reported on this step, before the model list. **List available models** then reads that saved provider.

Listing interfaces differ by vendor. OpenAI-compatible instances commonly expose `GET /v1/models`; Anthropic uses its own authentication and cursor pagination, and Ollama uses `/api/tags` with selected-model details from `/api/show`. Vendors without a verified adapter offer preset suggestions and manual setup.

Review the returned IDs and their field sources. Select all chat candidates, confirm suggestions you have checked, or apply reviewed context/output limits to a selected group. Unknown fields stay unknown. When the live listing and the catalog disagree, CubePlex uses the listing value; choose the catalog source or type a value to replace it. Other conflicting sources still require a choice or an explicit value. If import reports that required settings are still missing, the message and the model row name those fields. Embedding, audio, and image-generation models cannot be imported as agent chat models. Missing prices are unknown estimates, not free service.

Use **Search models** or **Show selected only** to narrow the list. Each row names its missing required fields. **Import selected models** stays disabled until those fields are resolved; **Review selected models** opens the selected rows that need attention. Confirmed values and chosen sources update the ready count immediately. Context and output limits must be positive whole numbers, with output no larger than context.

Connection and capability checks allow up to 30 seconds per request for gateway latency. Pending models stay visible while checks run, and failures show the upstream reason or the timeout. Only models that pass their required checks can be enabled.

CLIProxyAPI listings are matched against the models.dev provider snapshot shipped with CubePlex. An exact invocation ID fills context, output limit, input modalities, and reasoning as declared values. When the same ID exists at several providers, CubePlex uses the official Anthropic, OpenAI, Google, or xAI record. A single known suffix such as `thinking` or `high` is removed only when the full ID is absent; `fast` and `preview` are kept. A price is copied only when it is greater than zero. Models the snapshot does not recognize stay listed with empty limits, and those two numbers can be typed in. Edited values replace the catalog entry. For Ollama, select up to 100 models and use **Load selected metadata** before reviewing their fields.

**Import selected models** creates disabled rows in batches of at most 100. Existing IDs are preserved and skipped, including on retry. Discovery previews expire after 10 minutes; rediscover after expiry or a calling-configuration change. Provider creation can be recovered for 24 hours using the same discovery receipt. A deleted provider cannot be recreated by replaying its receipt.

Run model tests, then choose **Enable verified model** (or finish the wizard to enable passing models). Tests check actual streaming and a completed tool call, plus declared reasoning and image input. A failing required capability leaves the model disabled. **Model Settings** lists only enabled models.

Editing endpoint, key, limits, or calling capabilities marks old evidence **Verification pending**. Already enabled models remain usable. A disabled imported model needs a passing test of its current configuration before activation or reactivation. Calls already bound retain their snapshot; new calls and delayed/resumed starts bind current configuration.

On upgrade, the normal deployment migration adds the discovery columns. Existing enabled models stay enabled. A model that already has a test result but no configuration fingerprint shows **Verification pending** until it is retested, and it remains selectable. Models that have never been tested stay available. Stored prices, including zeros, are left unchanged.

<!-- Screenshot pending: vendor selection (CLIProxyAPI), discovery field review, test results and enable action; capture in light/dark themes. -->

Open a model and edit **Model calling configuration**. The provider **Advanced** section sets the default for models that do not have their own configuration. Imported models keep their own capability overrides; **Use provider configuration** on the model removes that override. Forms submit only changed fields with the displayed revision, so concurrent edits require a reload. New image declarations require a vision pass before image attachments are offered, including on an enabled manual model. Its text calls remain available. Reasoning verification uses a small output budget, raised only when needed to fit an explicitly mapped thinking budget and always bounded by the saved output limit.

A current failed reasoning test removes the corresponding explicit controls from the picker and admission checks. Default and enabled text use remain available. A failure from an older configuration does not certify the new one or restrict its newly reviewed mappings.

## External agent connections

To save an external worker draft directly, POST to `/api/v1/admin/agents` (organization) or `/api/v1/ws/{workspace_id}/external-workers` (workspace). Supply `name`, `protocol` (`workflow`, `chatflow`, `agent`, `hermes` or `a2a`), `endpoint` and `api_key` (optional for anonymous A2A). The protocol is fixed from creation. Read the draft with GET on `/{id}` (organization) or `/{id}/manage` (workspace). Keys are encrypted and omitted from responses. PUT the full draft to `/{id}/draft`. Omit the key to retain it, or supply a new key when changing an authenticated endpoint or CA. Saving creates no separate connection and does not publish the worker.

For **Dify Agent**, enter the service URL ending in `/v1` and an application key. **Save and test** checks `/info` for `mode=agent` and reads the published `/parameters`. Legacy `agent-chat`, other modes and unavailable definitions block publication. On the Worker details page, choose **Refresh inputs** to check again. Review the timestamp, added, changed and removed fields, and read-only variable names, types, requirements, defaults and options. Expand **Capabilities** for the full definitions. Unsupported input types are flagged. Agent fields use their original names without manual mapping.

POST `/{id}/check` to test the saved draft. Read the time, measured capabilities and errors in `last_check`. Repeat the check to refresh. Save and check responses include `duplicate: true` if another Dify Worker in the same scope uses the same URL and key. You can continue. Test again after changing the URL, key, certificate, timeout or remote Profile. A mismatched remote type blocks publication. POST `/{id}/publish` to publish a verified draft. Changing a draft key leaves the current release intact. Restoring a revision to a draft checks its credential. Publish again to switch new calls to that version.

Organization administrators use `/api/v1/admin/external-agents`. Workspace administrators use `/api/v1/ws/{workspace_id}/external-agents`. Create with POST, list or read with GET, and change settings or toggle `enabled` with PATCH on `/{id}`. Supply a name, `kind` (`workflow`, `chatflow`, `agent`, `hermes` or `a2a`), and service endpoint. Dify and Hermes require a bearer `api_key`. Omit it on POST for anonymous outbound A2A. New connections start disabled with access denied. Keys are encrypted and masked. On PATCH, omitting `api_key` preserves the current authentication. Supply a key when changing an authenticated endpoint or private CA, or when switching from anonymous A2A to another protocol. For A2A only, send an empty string to remove the key and use anonymous access. Check `GET /{id}/references` before rotation. DELETE returns 409 while a role or outstanding task references the connection.

By default, use a private address (RFC 1918 or IPv6 ULA). For exceptions, set `CUBEPLEX_MULTI_AGENT__TRUSTED_ENDPOINTS` on the API and workers to a JSON array of exact base URLs, including scheme, host, port and path. The default is `[]`. Public endpoints require HTTPS. Loopback requires literal `127.0.0.1` and a service in the same network namespace. HTTP exposes credentials and content in plaintext. Prefer HTTPS with a valid hostname. Optional PEM CA trust applies only to that connection. Redirects and DNS answers containing prohibited addresses are refused.

Record the remote run count, call `POST /{id}/check` twice and confirm the count is unchanged. Dify reads `/info` and `/parameters`. Hermes reads `/v1/capabilities` on the Runs service. A2A checks the Agent Card against the configured interface. Review the timestamp, revision, reachability, confirmed capabilities and error. Saving edits clears the previous result. A successful check does not prove that a business task can run.

For outbound A2A, a successful Agent Card check confirms the interface. The remote service can still reject or fail a task. Dify Chatflow and Agent replies omit `<think>…</think>` blocks. Replies with unmatched tags or no visible answer are withheld.

For A2A tasks, include the goal and constraints (such as “draft only, do not send”) in the assignment. When you select fields, CubePlex sends one text part with JSON keys `goal`, `fields` and `sources`. It omits conversation history. Check `input_sources` on the external operation and compare the returned receipt with the remote record. For a follow-up, supply `continue_task_id` from a successful task with a context on the same connection and task tree. Unsupported interfaces or text formats return `a2a_unsupported`. An interrupted stream or inconsistent task, context or artifact identity leaves the result unconfirmed. Query the existing task before resubmitting.

## SuperAgent models and environment

Use [DeepSeek Flash](#register-deepseek-flash) to verify the connection. The saved model test streams a reply, requests an `echo` call with `ping`, sends the result back with the call ID and checks for a final text response. These requests use the provider’s API quota. Run the test again after changing credentials or model settings.

You can also use a compatible vLLM or SGLang server. Choose OpenAI Chat Completions and enter the base URL ending in `/v1`.

Members can list verified choices at `GET /api/v1/ws/{workspace_id}/superagent-models`. Organization administrators use `GET /api/v1/admin/superagent-models`. Keep both `provider_id` and `model_id` even when names match. No preset is required. Stay within the returned temperature range and output token limit. Omit temperature when its bounds are null and choose only listed reasoning modes. Ordinary conversations keep their preset and fallback settings.

Manage variables at `/agents/{agent_id}/environment` under the same workspace or admin API prefix. GET lists metadata. POST creates a local variable with `env_name`, `secret_value` and allowed `hosts`. In a workspace, POST with just `workspace_env_id` grants access to a shared variable. Select the returned IDs in the version's `env_ids`. Local values take priority over selected shared variables with the same name. Separate definitions can use identical names. Delegation does not forward the environment.

PATCH `/{entry_id}` with a new `secret_value` to rotate a local value, or DELETE the entry to revoke access. Rotate shared values in the workspace vault. Secrets require the egress proxy and appear in the sandbox as placeholders. Rotation invalidates old instance placeholders. Removing a local entry can expose an explicitly selected shared variable of the same name, so revoke both entries to remove access entirely.

## Publish and distribute SuperAgents

In **Edit draft**, search for published Workers and drag them onto the canvas, or use **List** and the Add and Remove buttons with the keyboard. Select a Worker to inspect its available fields and capabilities. Select the lead agent to edit its settings. A line means the Worker can be chosen. Moving nodes, zooming or resetting the layout only changes the current view. Removing a line keeps the Worker.

For A2A Workers, the canvas and list show skill IDs and default input and output formats from the latest successful connection check. Run the check again after editing the connection or if an earlier check did not record these details. Opening a node does not contact the remote service.

Save a new draft once to enable autosave. Wait for the draft number before leaving. If saving fails, your changes remain in the editor. On conflict, compare the server draft before choosing to replace it. The details view is read-only. Members see only permitted published Workers. For distributed assistants, make a private copy to edit the candidates.

New SuperAgents default to **Autonomous** (`dispatch_mode: autonomous`). When the supervisor delegates to a native or external worker, the original task stays active while it waits. The supervisor resumes on receipt and publishes one final answer. If the worker fails, the supervisor receives the failure status without a result and can explain what is missing. The execution graph shows each attempt separately. Choose **Delegate then summarize** (`summary_only`) for read-only summaries. Existing drafts, copies and restored revisions without a mode keep this behavior. Publishing affects new tasks. In-flight work keeps its revision.

To deliver the exact original, the supervisor sets `deliver_original: true` on `read_task_result`. The result preserves the original text (including amounts and voucher numbers) and file versions. A combined answer lists authorized result IDs in `sources`. Access to the answer requires continued access to the contributing workers.

If a read-only lookup fails, the supervisor can delegate to another specialist with `replaces` set to the failed task ID. Dependent steps cannot use a failed prerequisite. Independent steps continue. When a required step has no substitute, the supervisor should ask how to proceed. On closing with gaps, the task lists `unmet_requirements`. With usable results it returns `business_status: partial`, `status: failed` and a `final_result_ref` for `GET /results/{result_id}`. With no usable results it fails without a final reference. A complete delivery returns the same ID in `result_ref` and `final_result_ref`.

An autonomous supervisor can send independent steps together using `delegate_task` with `additional_steps`. Dependencies must reference earlier tasks in the same goal revision. Within a batch, `$0` names the first task and `$1` the first additional step. `start_after` delays execution and `submit_after` delays result publication. Approved steps proceed as soon as their prerequisites succeed, even while unrelated work continues. Results arriving within 300 ms may share a queued decision. Results received during a decision trigger another decision.

Each goal allows four workers to run concurrently across native and external services, subject to workspace and platform capacity. Delegation can go three levels below the root and reach the same worker eight times per goal. Technical retries do not use another delegation. There is no separate total limit on decisions or delegations.

Each new message to an autonomous supervisor starts an independent goal by default. While one waits for a city or another detail, you can send another request. Answer questions on the corresponding task card. **Add details** keeps the current goal revision. **Change goal** replaces the goal, increments its revision and stops unfinished child tasks. Completed results remain available for authorized reuse. Earlier questions cannot resume the new goal.

API clients can send `POST /api/v1/ws/{workspace_id}/tasks/{root_task_id}/inputs` with `client_message_id`, `goal_revision`, `kind` (`supplement` or `change_goal`) and `content`. Include `attempt_id` to guard against changes since the card loaded. Retry an identical request with the same ID to get the current task without repeating the change. A stale revision or a reused ID with different content returns 409. Start a new goal after completion.

After receiving a result, the supervisor can add a step and explain why in the task details. It selects only the fields the next worker needs. For example, `{"voucher": {"result_ref": "ares-proof", "path": "/id"}}` copies the original ID from the delivered result. Paths are JSON Pointers into the result data. Each step accepts up to 32 scalar fields and 32,000 bytes of encoded inputs. The platform rejects results from another task tree or results the supervisor can no longer read. Rewording the assignment reuses the same task. A technical retry adds an attempt. Recalculating with a new receipt creates a separate step.

For autonomous delegation, review the recipient, action and inputs in the conversation before approving. An approval expires after 24 hours and covers one attempt only. A new target or changed input needs a new approval. Denying the request or losing permission prevents the write. To restrict a goal to reads and drafts, set `read_only` to `true` on the original message API request.

Administrators can set `risk_rules` in the SuperAgent draft API. Use the external Worker ID or `worker_id/tool_name` for a native worker’s MCP tool, `execute` or `delete_file`. Set `read` or `draft` only for capabilities that cannot make business changes. Use `allow` for preauthorized writes, `deny` to block them and `confirm` for sensitive or unknown actions. Unlisted actions in these categories require confirmation. Both the original and current policies apply.

For an autonomous follow-up, `delegate_task` accepts `continue_task_id` from a successful result delivered by the same external Worker in this goal revision. Both policies must classify the Worker as `read` or `draft`. Use the most recent task in the chain. Repeating the same predecessor and inputs returns the same task. The connector reuses the session only when the protocol supports it.

Each new goal uses the current publication and your selected main model. It pins all eligible local Workers, including their tool lists, skill versions and model settings, before the first delegation. Changing your main model affects later goals only. A native Worker uses its own model or workspace preset. Permissions remain live. A changed connection target, protocol, identity or credential requires confirmation before sending. The task stores connection fingerprints and revision numbers without secrets. Remote services control their own configuration.

Save, publish and restore with the current `draft_version` in the `If-Match` header. Each operation advances the version. On 412, copy your edits, reload and reconcile them with the latest draft. Older clients may omit the header but cannot detect stale edits. Publication accepts optional `version_name` and `notes`. A trial is optional, even after edits or a failed trial. Check the live marker in revision history before starting a task.

Use `/api/v1/admin` for organization definitions or `/api/v1/ws/{workspace_id}` for private definitions. POST to `/superagents` with `name`, `system_prompt` and a verified `model` containing both IDs above. Optional fields include `description`, `avatar`, `worker_ids`, built-in `tools`, `mcp_tools` (each has `connector_id` and `name`), `skill_version_ids`, `env_ids` and `policy`. Put generation parameters inside `model`. Policy accepts `enabled`, `member_access` (`all`, `none` or `selected`) and `allowed_user_ids` for selected members.

Create organization Workers under `/agents`. Native Workers use the same model fields. External Workers take a name, description and `connection_id` instead of a prompt and model. Use `/agents` for workspace native roles and `/external-workers` for workspace external roles. Keep the connection itself in `/external-agents`. Choose organization Worker IDs in organization drafts and workspace Worker IDs in private drafts.

Under `/superagents/{id}`, PUT a complete `/draft`. POST `/preview` to validate the configuration without running a model, starting a conversation or sending data to a remote Worker. POST `/publish` to make a new version. POST `/revisions/{revision_id}/restore` restores a validated draft only. Workspace administrators can read drafts and history at `GET /superagents/manage`. Members see published information at `GET /superagents` and permitted Workers at `GET /superagents/{id}/workers`.

Organization owners and administrators can select a **Trial workspace** in a saved organization SuperAgent draft and open **Run draft** before publishing or distributing it. Choose a workspace you belong to. Each trial checks your access to the assistant, published candidate Workers, models and connections. Candidates can run without distribution. The trial is private to you and that conversation. Switching workspaces clears the input and changes the history. A private copy gets no trial access. After a permission change, check access and start a new trial.

Workspace administrators can open **Run draft** in a saved private SuperAgent editor. Wait for edits to save, then send a message. Trials use your permissions, real models and connections, and can incur charges. Writes and actions with unknown risk require confirmation each time, even with `allow`. Continue a trial or choose **Clear context** to start fresh without deleting or cancelling previous work. After editing, start a new trial. Your previous snapshots and replies stay in trial history while you have access. Trial messages stay out of normal conversations, search, sharing and persistent memory. Publication is independent of trial results.

In **Trial history**, choose a snapshot to inspect its conversation and execution graph. Select a log entry to highlight the agent. Select an agent to see its inputs, replies, elapsed times and failures across delegations. A dashed line marks an unused candidate. Browsing never sends a task. **Stop trial** stops work in the selected trial. **Continue trial** uses that session while the saved version matches. After a failure, choose **Edit draft**, wait for the save, then start a new trial. This leaves the old snapshot and published configuration unchanged.

1. POST `/distribution/preview` under the organization assistant or Worker with the published `revision_id`, `scope: selected` and `workspace_ids`. Use `scope: all` without IDs to include future workspaces, including Personal. An empty selected list revokes distribution.
2. Review each workspace and the `future` entry. Existing grants are `satisfied`. Confirm each `grantable` ID and each connector with `needs_grant: true`. A `personal` connector still requires each member to authorize it. Repair `unavailable` dependencies before proceeding. A same-name tool cannot replace the selected connector.
3. PUT `/distribution` with the same target, preview `token` and `confirmed_ids`. On 409, preview again. Withdrawing one assistant leaves shared dependencies intact. New dependencies require their own approval.

Workspace administrators can PUT `/superagents/{id}/default` to select a usable default and PUT `/superagents/{id}/policy` to disable a distributed assistant or narrow its audience. Organization updates preserve local restrictions. POST `/superagents/{id}/copy` to create an independent private draft. Review the worker bindings, add private variables and check the audience before publishing. The copy receives no credentials. If `available` is false, check current grants, model verification and personal connections.


For a distributed native Worker, use PUT `/agents/{id}/restriction` to narrow access or POST `/agents/{id}/copy?model_id=...` with a valid workspace preset. Use PUT `/external-workers/{id}/policy` to narrow access to an external Worker. Disabling a required Worker makes every assistant that uses it unavailable in that workspace. Its `GET /superagents/{id}/workers` endpoint returns 404 until access is restored.

After saving an external Worker, an organization administrator tests the draft with POST `/api/v1/admin/agents/{id}/check`, then publishes and distributes it after a successful check. Recipients use the organization’s credentials without seeing the key or editing the source. Workspace administrators can review the destination in `GET /external-workers/manage`, then POST JSON to `/external-workers/{id}/copy` with the workspace entry’s `active_revision_id` as `revision_id` and their own `api_key` (optional for anonymous A2A). On 409, refresh and review the destination again. The independent draft inherits neither the key nor the check result. Withdrawing distribution blocks new calls to the organization Worker in that workspace and leaves private copies intact.

## Manage agents in the browser

Open **Agent center** in organization administration (`/admin/agents`). Create a SuperAgent or a Worker, save its draft, enter revision notes and publish. Publishing a new revision updates spaces already receiving it. Preview distribution to selected spaces or all current and future spaces. Review withdrawals and each dependency before confirming. Repair unavailable dependencies first. **Restore to draft** leaves the live revision unchanged.

In a workspace, open **Agent center** (`/w/{workspace_id}/agents`). Administrators can set an available SuperAgent as default. For an organization entry, disable it locally, restrict access to selected user IDs or choose **Copy to private draft**. For external Workers, check the destination, supply a private key if required and test the copy. For native Workers, choose a workspace model preset. Check the draft and audience before publishing the independent copy. Members see only permitted resources. **Models** opens provider management for organization administrators and lists verified models for others. **Developer docs** opens `/docs/guide`.

<!-- Screenshot pending. Show distribution preview and the workspace copy action with sample data. -->

### Connect and reuse a Worker

1. Choose **Native Workers** for a local role. For Dify Workflow, Chatflow, Agent, Hermes or A2A, choose **External Workers** and create a Worker. Select the protocol. Enter the URL, API key, timeout and audience. Enable the Worker when ready. Use HTTP only on trusted networks. For HTTPS you can supply a private CA. Dify and Hermes require a key. For anonymous outbound A2A, leave the key blank on creation. Checks and calls then omit the Authorization header. Authenticated connections require a new key when changing the destination or CA.
2. Choose **Save and test**. This checks the saved service without starting a task. For Dify Workflow or Chatflow, review each field’s type, required flag, maximum length and options. Map the remote field to a local input name or leave it blank to keep the original name. If a field maps to `query`, use the task text as its value. When a previous result also supplies that field under its remote name, CubePlex accepts an exact match and records the result as the source. A mismatch stops submission. Save the mapping and test again. The Hermes remote Profile belongs to Hermes. Configure the CubePlex Profile under SuperAgents.
3. Review the check result and choose **Publish saved draft**. Select that Worker in each SuperAgent. Select MCP tools by connector and Skills by installed version. After saving a draft, edit it to add a secret with allowed hosts or reference a workspace variable. Select the variables to use and save again.
4. Preview distribution. Confirm each missing grant explicitly. If dependencies change, review the refreshed preview and grant again. Reload the page if the published revision changed. A private copy needs its own credentials.
5. Open the connection to review affected Workers and pending tasks before rotating a key. To delete it, reassign linked Workers, publish the changes and resolve outstanding tasks. Confirming deletion removes both the connection and its credential.

After a successful Workflow or Chatflow check, `GET /superagents/{id}/workers` in the workspace and the supervisor’s `list_agents` tool expose `input_constraints` by local field name, including type, required status, allowed values and maximum length. New conversations require access to every required Worker. Restoring access lets members start new conversations again.

<!-- Screenshot pending. Show Workflow field mapping and connection references with sample data. -->
