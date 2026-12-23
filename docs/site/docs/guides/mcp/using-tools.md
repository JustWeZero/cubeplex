---
sidebar_position: 3
title: Using Tools
---

# Using Tools in Conversations

Once MCP connectors are enabled in your workspace, the agent can call their tools automatically. You do not need to enable anything per conversation — all enabled connectors are available by default.

## How the agent decides to use tools

When you send a message, the agent sees the list of available tools from your workspace's enabled connectors. If your request would benefit from external data or an action, the agent calls the appropriate tool on its own. For example:

- "What are the open issues assigned to me on GitHub?" triggers the GitHub connector.
- "Search for recent articles about transformer architectures" triggers a web search connector.
- "Post a summary of this conversation to Slack" triggers the Slack connector.

You do not need to name the tool explicitly. The agent matches your intent to the right connector. That said, you can be specific if you want to force a particular tool:

> Use Exa to find academic papers on climate modeling.

## Reading tool results

When the agent calls a tool, the conversation shows:

1. **Tool call indicator** — A label showing which tool was called and a summary of the input.
2. **Tool result** — The data returned from the external service, incorporated into the agent's response.
3. **Citation** — A badge or annotation showing the connector and source that provided the information. Citations help you verify where the data came from.

The agent weaves tool results into its natural language response. You see the tool call details alongside the text so you can trace every claim back to its source.

## Multiple tool calls

The agent can call multiple tools in a single turn. For example, if you ask:

> Compare the latest GitHub issues with our Linear backlog and summarize the overlap.

The agent may call both the GitHub and Linear connectors, then synthesize the results into one response.

Consecutive tool calls collapse into one line that shows how many were called and how many finished. Thinking between those calls stays inside the line. A written answer ends the group, and later calls start another. Finished groups stay collapsed after you refresh the page. Expand a line to see each call and the thinking around it.

## External job receipts

In test deployments with tool jobs enabled, a native Worker can submit a long-running job and use other tools while the result is pending. This also works with delegation disabled. The Worker selects the submit and status tools from the published MCP catalog. Both must still be authorized, and the status tool must be approved for repeated reads in both the published and current policies.

A receipt means the service accepted the request. The result is still pending. Reading the local receipt does not contact the service. Replaying the same accepted call returns the original receipt. If acceptance is uncertain, check the external service before submitting again.

While the Worker continues working, the dispatcher checks the authorized status tool after two seconds, then backs off and respects service rate limits. Running responses do not trigger model calls. When a job finishes, the Worker receives an internal notification after its current tool batch. This notification never counts as a user message or approval.

One result can start the next job while other jobs are still running. For example, the Worker can use the first completed report to request a follow-up analysis. Results arriving together keep separate job IDs. Before finishing, the Worker must read each ready result and each failed job’s reason with `read_tool_job`.

Workspaces take turns when several have checks due. Each dispatcher starts four background polling slots at staggered times over the first second. Across dispatchers, each connector allows one background request at a time and at most one status check per second. Slower provider limits still apply. These checks run outside the Worker execution slots.

The Worker uses `read_tool_job` to read an inline result or call a separate read-only tool. It can bind arguments from the submission receipt and final status, for example `{"tool":"ops__download","args":{"id":{"from":"observe","pointer":"/artifact_id"}}}`. The published and current policies must both authorize the read. If either response indicates expiry (for example `expires_in` or `expires_at`), CubePlex downloads the result before sending the ready notification. Otherwise the first read downloads it. Concurrent readers share the encrypted copy for that revision.

For large results, concatenate the `json_chunk` result strings in order. Pass `next_cursor` as `cursor` until it is null. A cursor works only for that workspace, job and revision. Each page requires current access, including after a restart. A notification alone does not count as reading the result or completing the task.

A failed job reports its failure. An unfamiliar status, an invalid result or a provider error requires verification. Temporary download failures retry without submitting the job again.

When no independent work remains, the Worker can call `yield_for_jobs` or end its turn. Either way, a pending job keeps the task open. CubePlex saves the conversation and releases the execution slot for other sessions. When a result arrives, the same Worker resumes automatically with its remaining execution time, even if you closed the page. This also applies to a delegated Worker. You don’t need to resubmit the request or create another task.

While the task is waiting for an external result, send an additional instruction to the same run with `POST /api/v1/ws/{ws}/conversations/{conversation_id}/steer` and the fields `run_id`, `steer_id` and `content`. Reuse the same `steer_id` when retrying the same instruction. The Worker resumes once and keeps tracking unfinished jobs. If a job succeeds or fails during a write approval, the approval stays open. Only your answer can authorize or decline the write. The Worker receives the saved status after the tool batch finishes.

If the service restarts, CubePlex continues tracking each accepted job by its saved receipt. A lost notification can delay recovery until the next scan. If the checkpoint cannot confirm whether a tool ran, the task pauses for review.

Waiting for days uses no active execution time, including for autonomous goals. Each job has its own deadline. When one expires, the Worker can handle the timeout while other jobs continue. If the active execution budget runs out, the task stops with an execution timeout.

### Trusted connector callbacks

When submission and status use the same connector, an operator can enable callbacks by adding an entry to `tool_jobs.callbacks` in the backend secret settings for all processes. Set `connector_id` to the installed connector ID and `secret` to a unique random string of at least 32 characters shared only with that service. Leave `authoritative` false to trigger an early status check. Set it to true only if the service can supply the authoritative status tool response. Neither the Worker nor the event can choose a verification URL.

The submit request carries `X-Cubeplex-Job-Id`. After acceptance, POST JSON over HTTPS to `/api/v1/tool-jobs/callback` (up to 1 MiB). Set `X-Cubeplex-Signature` to the lowercase hexadecimal HMAC-SHA256 of the exact body bytes using the UTF-8 secret.

```json
{"connector_id":"<connector ID>","job_id":"<header value>","remote_id":"ticket-9","event_id":1,"timestamp":1798000000,"observation":{"phase":"done","data":"report"}}
```

Use the original receipt ID with its original type, a strictly increasing positive event number per job and the current Unix time in seconds (within five minutes). Retry with the same signed bytes. HTTP 204 acknowledges processing. If the callback arrives before the submit receipt is saved, the server returns HTTP 425 with `Retry-After: 1`. Retry after one second. When the receipt ID matches, CubePlex also schedules an immediate status check even if the sender never retries. Omit `observation` for a hint. An authorized terminal observation can resume the Worker immediately. A missing callback leaves a fallback check every five minutes, subject to service limits. Other connectors keep normal polling.

### Track a job submitted through an ordinary tool

When a direct MCP call succeeds with a JSON object, CubePlex stores an encrypted copy and returns a local `receipt_id`. If it represents a job, the Worker can call `start_tool_job` with `"mode":"attach"` and, for example, `"submit":{"receipt_id":"trcp-0123456789abcd","remote_id":"/ticket"}`. Keep the usual status and result bindings. Omit the submission tool and arguments. The pointer selects the ticket in the saved response.

Only the original caller in the same run and goal revision can attach the receipt. CubePlex checks current permissions and the original tool and credential bindings. A remote ticket by itself cannot authorize tracking. Repeating the attachment returns the same handle without another submission. CubePlex checks status immediately when rate limits permit. Read a ready result with `read_tool_job`. If the result cannot be verified, check the provider before considering another submission.

### Follow a job on the task card

The task stays **Running** while the Worker has other work. **Waiting for external results** needs no approval. Choose **Open side panel** to see active and ready counts, each local job ID, acceptance time when known, and its latest authorized status. Reloading restores the current view. Ready means the result is available to the Worker. The goal can still have work left. A timeout ends tracking without confirming the provider stopped. For an uncertain outcome, check the provider's records before submitting again.

Choose **Cancel job** beside the ID to stop that job. If prompted, choose **Approve remote cancellation** or **Stop tracking only**. Only provider confirmation proves remote cancellation.

Operators can join `tool_jobs.id` to `tool_job_events.job_id` and follow each event by `id`. Compare `accepted_at` with `observed_at` for time from acceptance to discovery. Without a trusted provider finish time, detection latency is unavailable. For a suspended Worker, compare `requeued_at` with `injected_at` for scheduling and checkpoint delivery time. For an active Worker, delivery can occur without requeueing. Compare `injected_at` with `next_decision_at` for time until the next model decision and `result_read_at` for the first successful read. Missing timestamps mean the stage was skipped or has no recorded evidence.

### Jobs started by a subagent

A native Worker can use `subagent` only when both its published tools and its current policy allow it. Each call has its own checkpoint. While the child waits, the parent receives a pending receipt and can continue other work. After a restart, the child reads its own result. The parent receives the child’s answer once, identified by the original call, even when several children finish out of order.

A temporary child without durable host support cannot submit external jobs. If the submission needs approval and the child has no approval channel, the request is rejected before it reaches the provider. Direct Workers can run jobs with `subagent` disabled.

### Interrupted submissions

* `prepared` means the request has not been sent. The Worker can send it after checking the original arguments, permissions and approval again.
* `tracking` means the provider accepted the job. If the Worker stopped before recording its reply, it restores the original receipt only when every other call in that batch has a known outcome. Otherwise the run waits for review.
* `needs_review` means the outcome is uncertain. Check the provider's records before requesting another submission. A new call with identical arguments can create a second job.

If the provider supports lookup by idempotency key, CubePlex checks the original request with a read-only tool on the same connector. It resumes tracking only when the key matches and the receipt is valid. It never submits a second job to check the first.

For example, a provider can declare `"x-cubeplex-idempotency": {"argument": "request_key", "lookup": "lookup", "lookup_argument": "item", "echo": "/proof"}` in the submit tool's input schema. CubePlex supplies the local job ID as `request_key`. The published `lookup` tool must have read permission, accept the same key as `item`, and return the original receipt with that key at `/proof`.

## Progressive disclosure

When your workspace has many connectors enabled, CubePlex uses **progressive disclosure** to keep the agent efficient. When the combined tool definitions would take up too much of the model's context window, the system stops loading every tool upfront and instead:

1. Groups each connector's tools into a named, deferred group rather than loading them all into the agent's context.
2. Shows the agent a lightweight summary of what each group can do.
3. Loads a group's full tools on demand, only when the agent decides that connector is relevant to your request.

This kicks in automatically once enough connectors are enabled (it needs at least two before it activates) and the tools grow large relative to the context window. You do not need to configure anything — it is an automatic optimization that keeps responses fast even when dozens of connectors are enabled.

## What you can ask the agent to do

Here are common patterns for each connector category:

### Development tools

- "Show me the last 5 commits on the main branch" (GitHub)
- "Create a new Linear issue for the login bug" (Linear)
- "What Sentry errors happened in production today?" (Sentry)
- "Find the Confluence page about our deployment process" (Atlassian)

### Productivity tools

- "List my Notion tasks that are due this week" (Notion)
- "Check my Asana project for overdue items" (Asana)
- "Send a Slack message to #engineering with today's standup summary" (Slack)

### Web search

- "Search the web for the latest Next.js 15 features" (Tavily / Exa / WebTools)
- "Find recent research papers about multimodal LLMs" (Exa)
- "Read the content of this URL: ..." (Jina AI / WebTools)

### Infrastructure

- "Check the Cloudflare analytics for our domain" (Cloudflare)
- "Look up the DNS records for example.com" (Cloudflare)

## Troubleshooting

**The agent does not use a tool I expected:**

- Confirm the connector is enabled: open the workspace **MCP** page.
- Make sure the connector is not disabled for your workspace (a "Disabled" badge means an org admin has suspended it org-wide).
- Try being more explicit in your request (e.g., "Use the GitHub connector to...").

**The agent gets an error from a tool:**

- **Authentication error** — The connector's credentials may have expired. Ask your admin to reconnect (OAuth) or update the API key.
- **Permission error** — The credential may not have the right scopes. The admin may need to re-authorize with broader permissions.
- **Service unavailable** — The external service may be temporarily down. Try again later.

**I do not see any tool calls:**

- Your workspace may not have any connectors enabled. Open the workspace **MCP** page to check, or ask your workspace admin to enable connectors from the catalog.
- The model you selected may not support tool use. Switch to a model that does (most modern models support tools).

## Next steps

- [Enabling Connectors](./enabling-connectors.md) — Enable more connectors in your workspace.
- [MCP Tools Overview](./overview.md) — Review the connector states and available integrations.

### Stop a job

Ask the Worker to use `cancel_tool_job` for one pending job. Other jobs in the task can still finish. Stopping or replacing the entire goal ends local tracking and prevents late results from restarting the old goal. Losing access or changing the bound connector or credential also blocks further reads and automatic continuation.

The task owner can POST to `/api/v1/ws/{workspace_id}/tasks/{task_id}/jobs/{job_id}/cancel` with the task's `attempt_id` and `goal_revision`. Set `local_only` to true to stop tracking without contacting the provider. When the response says `approval_required`, review the target in `approval.action` and the job ID and argument bindings in `approval.details`. To approve it, repeat the request with `approval` set to the returned `approval.key`. To decline the external action and stop tracking, repeat with `local_only` set to true.

`state: cancelled` means tracking ended. Check `remote_cancel` separately. Only `confirmed` means the provider reported cancellation. `requested` means it acknowledged the request, `unconfirmed` means the outcome is unknown, and `unsupported` or `not_requested` means no cancellation was sent. Check the provider before retrying an uncertain action.
