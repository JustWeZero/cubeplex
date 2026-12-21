---
sidebar_position: 1
title: Conversation Basics
---

# Conversation Basics

Conversations are where you interact with the AI agent. Each conversation is a persistent message thread scoped to your workspace, with full context carried across turns.

While a conversation is visible, CubePlex periodically checks for new messages and
background results. When nothing has changed, it skips downloading the history again
and keeps your reading position and expanded message cards. Checks pause while the
tab is hidden and resume when you return.

## Starting a conversation

When you open a workspace, you land on the home page with an empty input bar. Type a message and press **Enter** (or click the send button) to start a new conversation. CubePlex creates the conversation automatically and routes you to it.

You can also click **New Chat** in the sidebar to start fresh at any time.

### Start a multi-agent conversation

If your administrator has enabled multi-agent conversations for this workspace, open
`/w/<workspace-id>?multi_agent=true`. Check for **Multi-agent conversation** above
the input, then send your message. A queued task is waiting for a worker. You can refresh or reopen the conversation while you wait. After a
disconnect, the page resumes from the last applied event. If access is revoked,
the page clears the affected conversation and reloads what you can still see.

When a worker asks a question, the form remains available after a refresh.
Choose **Submit** to queue your reply for the same run or **Cancel** to stop it.

**New Chat** opens a regular conversation. Existing conversations keep their mode.

### Manage tasks in a conversation

The card under your message groups the original task, delegated work and any summary. **Result delivered** means the parent task received that attempt’s result. A summary can still be queued or running after the original task completes. The final reply appears with the original request.

The card opens while work is active. Select its heading to collapse it. Your choice survives updates and a refresh in the same tab. Questions stay available even when the card is collapsed. Use **Open side panel** for task controls, files and full results.

- **Follow up** sends a separate task to the same instance. It keeps the original task running.
- **Delegate** creates a child task for a specialist in a new instance. Under **Dependencies**, choose tasks from the same branch of work. **Wait before starting** delays execution until the selected result is ready. **Wait before submitting** allows preparation but holds the final result.
- **Cancel task and children** stops the selected goal, its unfinished delegations and automatic summaries, including work waiting for a worker. Independent goals and separate follow-up questions continue.
- **Stop all** closes the current execution generation. Reconnecting or restarting a worker cannot restart stopped tasks. A late reply may provide evidence of a remote action, but cannot trigger another delegation or answer. Check the external status separately before repeating an action.
- **Retry** starts a new attempt for a failed task. The task keeps its original role version and allows up to three retries.

### Choose a specialist and instance

Use the selector above the message box in a multi-agent conversation. Keep **Supervisor** for general requests or choose a published specialist you can use. The specialist uses its published model.

- **Automatic** prefers a compatible instance in this conversation.
- **New instance** starts a separate context, even for the same specialist.
- **Reuse** sends the message directly to the instance shown by its ID.

Reopening the conversation restores the latest specialist binding in the current view. If that instance is no longer available, refresh the list and choose a permitted target. A disabled role, revoked access or an incompatible version can prevent reuse.

## The conversation interface

The layout has three main areas:

- **Sidebar** (left) — lists your recent conversations, workspace navigation (skills, tools, memory, settings), and workspace switcher.
- **Chat area** (center) — the message thread and input bar.
- **Side panel** (right, opens on demand) — previews artifacts, attachment images, tool call details, or the sandbox browser. When the agent uses the browser skill, this panel opens on the **Browser** tab by itself and the live view follows the tab the agent is operating on. You can still take over at any time, or close the panel if you do not want to watch.

When the agent starts a **write** call, its tool row appears before the file content has finished generating. If the side panel is available, the file preview opens immediately and updates as the content arrives. The preview shows content being generated; the file is saved when the tool successfully executes.

If several files are being written at once, each tool row tracks its own content. The file already open in the preview stays selected as other calls update or finish. Click another write row to follow that file; later updates from other calls will not switch your selection.

![Conversation view with the chat thread and an artifact preview panel](/img/conversations/conversation-layout.png)

### Turn navigation

On a wide window, the left edge of the chat shows a column of short ticks. Each tick is one turn: your message and the agent's reply. The column stays quiet until you need to move through a long thread.

- A resting tick is a short, faint line.
- Moving the pointer onto a tick lengthens that tick and brightens it. The tick above it and the tick below it lengthen halfway, so the column ripples as you move.
- The preview waits a brief moment before it opens, so a quick pass along the column does not flash a card. Your question is bold and stays on one line, ending in an ellipsis when it does not fit. The start of the reply sits under it in regular type.
- Click a tick to scroll that turn into view. The turn is centered when it fits on screen, and it flashes so you can see where you landed.
- A long conversation opens on its latest messages. A small mark above the first tick means earlier turns are still unloaded. Click it to load them; the new ticks appear at the top of the column.

The column is hidden on a narrow window, and it is absent until the conversation has a turn to show.

:::info 📸 Screenshot placeholder
**Capture:** Chat with several turns. The pointer rests on one left-edge tick so that tick is long, the ticks above and below it are a little longer, and the preview card shows the start of the user message and the agent reply.
**Asset:** `/img/conversations/turn-nav-rail.png`
:::

The input bar sits at the bottom. It includes:

- **Model preset picker** — choose which model to use for this message.
- **Thinking control** — set the reasoning depth (Off, Low, Medium, High, Max).
- **Attach button** (paperclip icon) — add files to your message.
- **Text area** — type your message. Press **Enter** to send, **Shift+Enter** for a new line.
- **Send / Stop button** — sends the message, or stops a running response.

## Slash commands

Type **`/`** at the start of the composer (the whole draft is just the command
token) to open a filterable command palette. Keep typing to filter — commands
whose name (or alias) starts with what you typed appear first, ahead of weaker
keyword matches. Use ↑/↓ to highlight, **Enter** or **Tab** to run, **Esc** to
dismiss. Client commands never create a user message bubble for the slash text.

| Command | What it does |
| --- | --- |
| `/help` | List available commands in the palette |
| `/new` | Start a new chat (same as sidebar New Chat) |
| `/stop` | Cancel the in-flight run (only while streaming) |
| `/model` | Open the model / effort picker |
| `/effort` | Open thinking / effort control |
| `/rename` | Rename the current conversation in the sidebar |
| `/share` | Open the share panel |
| `/attach` | Open the file attachment picker |
| `/skills` | Open workspace skills |
| `/mcp` | Open workspace MCP connectors |
| `/compact` | Force-compact older context for this conversation (idle only) |

`/compact` does **not** post a chat bubble with the text `/compact`. It asks
the compaction model to summarize older turns. If that takes a moment, the
timeline shows a centered **Compacting context…** line and the composer stays
locked. When the summary is saved, that line becomes one stored **Context
compacted** marker, which remains visible after reload — it is not a user
message. If there is not enough history, or compaction fails, the waiting line
goes away and a short toast explains why.

Unknown text like `/zzzzz` with no match sends as a normal message (or steers
while streaming). Type a space after `/` to write a literal leading slash.

## What the agent can do

During a conversation, the agent can:

- **Respond with text** — standard conversational replies with markdown formatting.
- **Think** — show its reasoning in a collapsible block when thinking is enabled. Thinking that sits next to tool calls is inside the collapsed tool summary; thinking with no tool calls stays its own block.
- **Call tools** — invoke MCP connectors to reach external services (databases, APIs, SaaS products).
- **Execute code** — run commands in a sandboxed environment.
- **Generate artifacts** — produce downloadable files, live website previews, images, data files, and more. See [Artifacts](./artifacts.md).
- **Save memories** — store facts, preferences, or decisions for future conversations. See [Memory overview](../memory/overview.md).

## Per-message actions

Hover a completed assistant reply to reveal small action chips under the bubble:

- **Copy** — copy that turn's text reply.
- **Token usage** — the last LLM call's input/output/cache stats (session totals on the latest turn).
- **Info** — this turn's status and **Run ID**. A finished turn stays a quiet Info chip with the id (useful for `cubeloop trace` or **Admin → Traces**). If you stopped the reply, the network dropped, the model failed, or the previous run was cut off, the chip stays visible with a short label. Open it for the reason, raw error (when there is one), and a copyable run id.
- **Fork** — start a new conversation that continues from this turn.
- **Timestamp** — relative time; hover for the absolute time.

## Steering and stopping

While the agent is responding, you can:

- **Stop the response** — click the stop button (square icon) to cancel the current response. That is not a failure: the chip under the turn says **Stopped**, and any text already generated stays. The composer stays locked until the previous run has fully stopped.

If the browser disconnects mid-reply, the run keeps going on the server. The chip says **Reconnecting…** or **Connection lost** (with Retry) instead of treating it as a failed reply. Reconnect resumes the same turn; you can still press Stop.
- **Steer mid-stream** — type a message while the agent is still responding and press Enter. This sends a "steer" instruction that redirects the agent without waiting for it to finish.

When the agent needs your input (for example, a confirmation before proceeding), you can keep typing in the input bar. Text sent while the prompt card is waiting is queued as guidance for the same run; it does not answer the card. The agent receives that guidance after you answer, approve, deny, or cancel the card. Queued guidance survives a refresh and can be cancelled before the agent uses it.

Attachments remain unavailable while a run is active, including while an input or confirmation card is waiting. If you hard-stop a run, the composer shows cancellation progress and stays locked until the previous run has fully stopped.

Pressing the main **Stop** button while a question or confirmation is waiting
cancels that paused run without another model response. It clears the waiting
card and cancels guidance that has not reached the conversation history; input
already recorded in history stays there. This differs from answering or denying
a confirmation, which can let the agent continue. A successful Stop request
means cleanup was accepted; the composer waits for the server to confirm it is idle.

Stopping the current response and stopping background work are separate actions.
The main **Stop** button targets only the response whose Run ID is shown in the
conversation. Work that was already handed to the background continues. Open
**Background tasks** from the button after **Share** in the conversation header;
its badge counts unfinished tasks, and the right panel shows active and recent
completed tasks. Expand **View tool call and output** on a task to inspect its original
tool arguments and response, saved command, exit code, and execution output. Output
loads when you expand the task and refreshes while it is running. If the original
message is outside the loaded history, the saved command remains available. Use **Stop task** for one item, or **Stop all** when you intend
to stop the current response and all background work that belongs to the
conversation.

A successful Stop request means CubePlex durably accepted it; remote cleanup may
still be in progress. The UI keeps showing **Stopping** until the execution provider
confirms the result. Stop requests carry the run ID or conversation execution
generation, so retrying an old request cannot stop work that started later.

Background results appear as compact system events in the timeline, separate from
messages you send while steering a response. A task or monitor produces at most one
final event: success, failure, cancellation, or timeout. Expand a result event to
inspect the same task details and output, including calls made by subagents. Output
comes from the original task sandbox, even if the conversation later changes its
sandbox scope. Completed logs remain readable from that sandbox's persistent storage
after its container is restarted or reaped. Logs above the preview limit have a download link. If the backend
marks output unavailable, the details show the reason; temporary read failures
offer retry. See
[Sandboxes](./sandboxes.md) for command deadlines and recovery behavior.

## Managing conversations

Right-click (or click the three-dot menu) on any conversation in the sidebar to access these actions:

- **Rename** — give the conversation a descriptive title. By default, CubePlex auto-generates a title from your first message.
- **Pin** — pinned conversations stick to the top of the sidebar list so you can find them quickly.
- **Unpin** — remove a conversation from the pinned section.
- **Delete** — asks for confirmation, then soft-deletes the conversation and stops its active responses and background work. It leaves the sidebar immediately; if process cleanup is still running, CubePlex shows a one-time notice that the background work is still stopping. Messages are no longer available in that conversation; related artifacts leave the library and conversation surfaces. Rows and stored files are retained for integrity, cost audit, and future cleanup — not hard-wiped. There is no user-facing restore. Existing share links are not revoked by delete.

## Auto-generated titles

When you send the first message in a conversation, CubePlex uses the LLM to generate a short title summarizing the topic. If you prefer a custom title, rename the conversation from the sidebar menu.

## Using prior work

The agent can search conversations in your current workspace and review artifacts that are
visible to you. By default, it reads a small window of recent turns from a conversation so it
can quickly understand the relevant context. When needed, it can retrieve detailed historical
tool output for a specific result.

This access is read-only: the agent cannot delete artifacts through it.

## Reconnecting to a conversation

With multi-agent execution enabled, each card shows progress and pending requests. Use `?task_id=…` or `?instance_id=…` on a conversation link to filter the tasks. Removing the filter reloads all runs and approvals you can see. Reopening the page loads the current state. After a connection drops, the page resumes from the last update it applied. If that position has expired or your access changes, it reloads the state you can still see. Live text may skip fragments during a disconnect. The saved reply appears when it is available.

When retrying a message after an upgrade, use the same account, conversation, `client_message_id` and request body. The server reuses the original admission. Changed requests with that ID return 409. Under the workspace prefix, `GET /conversations/{id}/admitted-run?client_message_id=…` returns your run ID or null if there is no matching admission.

## Using an organization agent

An organization can distribute the same published agent to selected workspaces or to all current and future workspaces, including personal ones. Sharing with the public workspace alone does not grant access in a personal workspace. A workspace can restrict access further. After access is withdrawn, an old link or a saved agent ID cannot restore it.

Each workspace runs its own instances. Using the same agent in two workspaces does not share conversations, tasks, files or personal authorizations. New assignments use the latest published version. A private copy starts as an independent draft without credentials, grants or history.

## Explore task and agent activity

Use **Open side panel** on a card to inspect that group of tasks. Choose a root task, task or role. The selection stays in place when you switch views. The same controls work with the keyboard and on narrow screens.

**Agents** opens first. Select a node to see its assignments, input, progress and results. A return arrow means a result was delivered. Repeated assignments share a node with separate status counts. Recorded time adds up the intervals between each current attempt’s first and last recorded events, so parallel intervals can overlap. Unused candidates appear only when recorded for this goal and still visible to you.

Drag the divider or expand the panel. On narrow screens the panel fills the screen. Choose **List** and use Tab and Enter to select nodes. In **Files** or **Results**, choose **Preview** for UTF-8 text files up to 64 KiB. Close the preview and choose **Back to graph** to return to the same selection, zoom, scroll position and unsent follow-up.

- **Tasks** shows parent tasks and explicit dependencies. Expand **Attempts** to see earlier runs. Stopping a reply targets its run. Cancelling a task also affects its unfinished children. **Checking outcome** means the final outcome is still unknown. Check any external effects, then choose **Cancel task and children** and confirm to release the instance. This does not repeat the action. A dependency can still succeed after an explicit retry. If you cancel a goal, children waiting to start or submit results are marked **Cancelled**. Earlier failures stay **Failed**. A waiting task outside the cancelled branch fails if its required goal is cancelled or revised. Missing the deadline also ends the wait with a failure.
- **Agents** shows instances and delegation. Filter subscriptions and the latest 100 visible deliveries by type or start time. Arrows point from source to recipient. A message does not create a task dependency.
- **Tools** lists calls from loaded conversation history for the selected tasks. **Files** opens the task’s managed operation log. Select **File history** to follow a file across tasks.
- **Results** retrieves the current authorized version. Version 1 JSON arrays of objects can appear as tables. Rows with only a text `label` and a nonnegative numeric `value` appear as bars. Other formats and unknown versions appear as text. File links download the referenced version.

Under `/api/v1/ws/{workspace_id}/conversations/{cid}`, request `GET /graph` for tasks, instances, attempts, and links. Add `?root_task_id=…` to restrict the graph or use `GET /runs/{run_id}/graph` for the root containing a run. Resume `GET /stream` with the decimal `cursor` as `Last-Event-ID`. Apply a fresh graph on updates. Deduplicate by `event_id` and advance only after applying the update. Discard cached data and reload on HTTP 409, `snapshot_required` or an access change.

### Check usage for a goal

Open the task or agent graph to see elapsed time and the number of visible delegations. In the trial log, open the graph for the draft you ran. Trial usage stays separate from published runs.

Workspace admins can expand goal usage for tasks they can access. Authorized trial admins can do the same in a trial. Each provider request has a separate entry, including retries, fallback models and context compaction. Reopening a graph or resubmitting the same message does not create a request. Progress updates do not call a model. The supervisor reads short summaries and references, and access is checked again when it retrieves a result.

Estimates are grouped by currency. Cached tokens are excluded from regular input when the provider reports them separately. Missing usage, unavailable prices and unreported external costs appear as unknown. A partial estimate includes only calls with enough information to calculate a cost. It is not an invoice.

### Follow an autonomous goal from an API client

Open `/docs/guide` on your CubePlex deployment. Its Python example uses the `task_id` returned by `POST /conversations/{cid}/messages` as the root. Keep that ID when the attempt changes. A root can stay `running` between decisions. The Node.js and cURL examples wait until every visible task in that tree is `completed`, `failed` or `cancelled`.

To add details in the Python example, set `CUBEPLEX_SUPPLEMENT` to the extra text. Under the workspace prefix, `POST /tasks/{root_task_id}/inputs` accepts `kind` (`supplement` or `change_goal`), `content`, a unique `client_message_id` and the current task’s `goal_revision` and `attempt_id`. Changing the goal advances its revision. Retry an identical request with the same key to get the current task without repeating the change. On 409, read the task again and confirm the intended change before submitting a new key. Start a new goal after delivery.

For a partial delivery the root returns `status: failed` for compatibility and `business_status: partial`. Read `unmet_requirements` and fetch `GET /results/{final_result_ref}`. Compare the reply and gaps with the same conversation in Web. When history is incomplete, rely on the current task and authorized result. Stop reading and clear cached results if access is revoked.

### Read an earlier point in a task

Under `/api/v1/ws/{workspace_id}/tasks/{root_task_id}`, use `GET /timeline` to read committed events. Keep the first page's `through` and pass `next_cursor` as `after` for each following page. The default page size is 100 and the maximum is 500. Keep the live stream cursor separate. A gap can mean an event was filtered out. For a 409 response, refresh the snapshot and start again.

Choose **Replay execution** below a final reply. Select a recorded event, drag the timeline or step backward and forward. Select a task to inspect its input, agent version and any output already available at that point. Playback starts paused. Choose 0.5×, 1×, 2× or 4×. **Skip long waits** shortens gaps over three seconds to one second before applying the speed. The elapsed times always show the original recording.

Replay shows participants by default. **Include unused candidates** adds only candidates recorded at the start that you can still access. Missing history is marked. Replay reads saved events without calling models or external services or repeating actions.

`GET /replay?at=42` shows the state through sequence 42 without running the task again. Omit `at` for the latest state. Add `include_candidates=true` to see other candidates recorded when the task started that you can still access. Every request checks current access. If `history_complete` is false, part of the execution was not recorded or is no longer available.

Multi-agent share links show only completed root answers that were available when shared and remain accessible to the creator. Internal activity and files without a verified producer and version stay private.

## Task results and managed files

In a multi-agent conversation, a completed task carries a `result_ref`. Under `/api/v1/ws/{workspace_id}`, use `GET /results/{result_ref}` to fetch its text or JSON, producer, validation status and file references. A task update can inline the same envelope up to 4 KiB. The inbox receives references only. A validation status of `unknown` means the producer supplied no verified evidence.

With an inventory specialist published, try “Find the inventory specialist, ask it to check HX-9, and summarize its result when it arrives.” The supervisor can look up the role ID with `list_agents` and choose `wake_on_result: true` when delegating. The initial answer may only confirm the assignment. A successful delivery can start a separate summary task after a batch window of up to 60 seconds, capped at half the attempt timeout rounded down to whole seconds. If the model didn't request a follow-up, the specialist's own result remains available.

For an API client, save the original `task_id` from the message receipt. Read `GET /conversations/{cid}/bootstrap` under the same workspace prefix. In `tasks`, look for a specialist whose `parent_task_id` matches the original ID and a summary whose `follows` matches it. Fetch each completed task's `result_ref` separately. The supervisor's collaboration tool arguments and raw replies are omitted from saved model history and summaries. Access changes can block later reads. They cannot retract text already delivered to a user.

For a specialist, publish and allow the tools it needs. To read a published skill on demand, include `load_skill` in the role tools and allow it in the role policy. The worker checks that the published skill version is still enabled before returning its instructions as a tool result. `publish_file` accepts a name, UTF-8 text (up to 1,000,000 characters) and an expected version. Use 0 for a new file. Tasks under the same root can share versions. On conflict, use `read_file` with the returned file ID and `previous_version` before retrying. `delete_file` records a deletion while preserving historical versions.

Use `GET /managed-files/{file_id}/versions/{version}` to download an authorized version. Access is checked again on each request. Query `GET /file-operations?task_id=…` or `GET /file-operations?file_id=…` for changes, conflicts, failures and transfers recorded by managed adapters. The log returns 100 entries by default and accepts `offset` and `limit` (1–200). Ordinary reads and changes made directly by external MCP tools are outside this log.

## Delegate to an external service

In Agent Center, create an external Worker, choose its protocol and enter the endpoint, API key and audience. Prefer HTTPS on a private network. A private CA applies only to this Worker. **Save and test** reads capabilities without starting a task. Publish the Worker and add it to one or more assistants. Publish it disabled to block new requests.

To chat without a SuperAgent, open an available published Chatflow in **Agent Center** and choose **Start using**. Reopen the conversation from history to continue. Starting another conversation creates a separate remote session. Access is checked on each turn. Using the same specialist through a SuperAgent still requires that assistant’s permission and worker selection.

For a published Dify Agent, choose **Start using** to load its current form. A suggested question fills the message box so you can edit it before sending. If there are no inputs, send your message directly. Otherwise expand **Agent inputs**, check the defaults and complete the required fields. Zero and **No** are valid values. A field called `query` is separate from your message. Unsupported fields block sending and are identified in the form.

The first message saves the form values, including defaults. CubePlex resends them on each turn, even after a new release. Choose **Start a new conversation** to change the values. This loads the latest form and keeps the original chat in history. Start a new conversation if the form changed before your first message, the app rejects the old session, or the destination or credential changed. CubePlex does not move your conversation to another app automatically.

To send files, attach them to the message and enter a question. Under **Agent inputs**, select the uploads for each file or file list. These stay with the chat. To change them, start a new conversation. Unselected files go with this message only if the app allows attachments. Check the displayed file types, extensions, size and count limits. CubePlex upload limits also apply. Use only your own uploads from this conversation. If access is denied or an upload fails, CubePlex does not send the message to Dify. Uploading a file does not guarantee the Agent can read it.

While the Dify Agent replies, its task card shows the public answer as it arrives. A revision replaces the earlier text. Internal thinking stays hidden. Only a confirmed final answer appears in history. If the stream breaks, the partial text is not saved as a result.

Choose **Stop generation** on the task card, even before the first reply. CubePlex stops publishing the reply and asks Dify to stop using the original task ID and user. If the ID has not arrived, the worker waits up to four seconds for it after noticing the stop. **Cancelled locally** does not confirm that tools stopped or that changes were undone. If Dify only acknowledges the request or the stream disconnects after submission, the remote outcome remains unknown. Check Dify’s run history and the affected system before sending again. CubePlex retries only when it can establish that the request was never sent.

**Tool calls** opens while the Agent runs and collapses when it finishes. Reopen it in conversation history to review each call in order, including repeated uses of the same tool. If a call has no final status, it shows **Outcome unknown**. Failure summaries omit arguments, returned data and internal reasoning. Dify does not report a reliable duration for each call.

To continue a delegated Dify Agent conversation, pass the earlier task ID as `continue_task_id` and omit `inputs`. CubePlex reuses the original form and values, including defaults. You can attach a file for the new message. Start a new task to change inputs or if the original form is unavailable.

Expand a collaboration task to see each Dify Agent’s live answer and **Tool calls** under its own assignment. Choose **Stop generation** beside one assignment to leave parallel assignments running. Reopen the conversation to review confirmed answers and tool progress by task. The supervisor does not automatically resend an assignment whose outcome is unknown.

In the workspace API, call `POST /conversations?direct_agent_id={agent_id}` and send messages to `POST /conversations/{id}/messages`. The conversation fixes the recipient.

For a single run, choose **Start using** in Agent Center. Fill in the published Workflow fields or enter a text task for A2A or Hermes, then choose **Run once**. A2A requires a verified text interface and Hermes requires verified submission and status endpoints. If these checks fail or the form is unsupported, ask an administrator to check and publish the specialist again. Reopen the result in history. To run again, start a new run in Agent Center.

Under `/api/v1/ws/{workspace_id}`, send `POST /tasks/{parent_id}/external` with `agent_id`, `client_message_id`, `content` and optional `inputs`. The published specialist determines the destination. Pass `continue_task_id` to resume a successful session under the same root with the same specialist and target. Workflow returns a single result and cannot resume a session. Following up in the conversation reuses the authorized instance.

Before each request the worker checks current permissions, destination, protocol, identity and credential revision. A change before submission pauses the task. Review the changes or fill in missing fields in the task card. A rename or an unrelated membership edit needs no confirmation.

The initiator can read `GET /tasks/{id}/external` and send its `target_revision`, a unique `client_message_id` and any requested `inputs` to `POST /tasks/{id}/confirm-target`. A stale revision returns 409. When retrying a confirmation, reuse the same message ID (`client_message_id`) and inputs. Submitted operations stay associated with their original destination and credential revision. If the outcome is unknown, check with the provider before sending again. Changing the message ID or rotating the API key cannot rule out duplicate execution.

Inbound A2A is disabled by default. A workspace administrator can use `PUT /agents/{agent_id}/a2a-inbound` with `{"user_ids":["user-example"]}` for a private native Worker. An empty list disables access. Outbound grants never enable inbound access.

For A2A, the worker reads `.well-known/agent-card.json` under the configured endpoint and requires a matching interface URL. When the JSON-RPC interface advertises streaming, the worker uses `SendStreamingMessage` and publishes the assembled text after completion. Otherwise it uses `SendMessage` and polls a pending task with `GetTask`. The worker can request `CancelTask` once it has a remote ID.

Files uploaded together to a supervisor task receive versions in message order for each name. Delegate one immutable version using `attachment` with `file_id` and `version`. A native worker with `read_file` can read text and images. The file operation log identifies the recipient and the version in `expected_version`.

For A2A, enable `allow_attachment`. HTTP+JSON requires the card to declare both `text/plain` and the file MIME type. Originals up to 1 MiB can be UTF-8 plain text, Markdown, CSV, PNG, JPEG, WebP, GIF, PDF, DOCX, XLSX or PPTX. Images are limited to 25 million pixels. JSON-RPC accepts text only. If plain text fully meets the goal, you can set `accept_extracted_text: true` on the explicit external request to allow labeled UTF-8 text from plain text, Markdown or CSV when the original is unsupported. The external status records `attachment_delivery.mode` as `original` or `extracted_text`. When you see `attachment_unsupported`, supply a supported file or paste the required information. Access is checked again before sending.

When continuing a Dify or A2A conversation, the worker checks the original session and the identifiers supplied in the reply. If they conflict or the final reply loses the session, the worker keeps the original binding, reports `unknown` and publishes no result.

Check `GET /tasks/{child_id}/external` separately from the local task. `remote_id_received` reports whether the worker has a remote ID. The service may have started work even if this field is false. Local cancellation stops publication. Only a confirmed remote cancellation sets the external state to `cancelled`. If the state is `unknown`, reconcile with the provider before issuing another request. Only a temporary failure to establish a connection permits one automatic retry. A missing response never triggers another submission.

For five minutes, the dispatcher checks known A2A task IDs and Hermes run IDs using read-only requests. Without a verified reply, `verification` changes to `manual`. An autonomous task stays in **Checking outcome** and dependent work remains blocked. You can cancel the task and its children.

The initiator must still have access to the original Worker. Send the current `operation_id` and `state_version` from the status response, a unique `client_message_id` and `action` to `POST /tasks/{child_id}/reconcile`. Use `query` to check again or `record` to log a `conclusion` (`executed`, `not_executed` or `unknown`) and an `evidence_ref` such as a receipt number. Keep secrets out of the reference. Reuse the same message ID for identical requests. A conflicting revision returns 409. Manual records preserve the actor and time. Without a supported remote ID, verification starts in manual mode. For an autonomous task awaiting verification, recording `executed` or `not_executed` settles the operation but fails the local task because no result was received. Dependent steps cannot consume a receipt. Recording `unknown` leaves verification open.

The root task lists `pending_actions` for waiting steps. When no branch can proceed, check `business_status` for `waiting_confirmation` or `reconciling`. The timeline records `operation_reconciled` with the evidence reference and one `execution_finished` event per finished autonomous root with its business status, final result reference when available, unmet requirements and counts. Evidence received after cancellation never resumes work.

For authenticated inbound access, set `public_base_url` and use `/tasks/{parent_id}/a2a/{agent_id}` under the same workspace API. The parent owner can read `GET /.well-known/agent-card.json`, send one `ROLE_USER` text part with `POST /message:send`, poll `GET /tasks/{id}` and cancel with `POST /tasks/{id}:cancel`. This subset does not accept files or push notifications. Validate these behaviors on your target deployment before enabling production traffic.

### Connect a Dify app on an isolated network

Use the HTTPS API address of a self-hosted Dify deployment, for example `https://dify.internal.example/v1`. Store each app's API key as a separate `agent_adapter` credential. Configure Dify's models, embedding services, tools, knowledge sources and workflow nodes to use internal services only. Block public network access from both systems and verify the workflow with an internal test input. A local Dify endpoint alone does not guarantee offline execution.

Before submission, the worker checks `GET /info` and `GET /parameters`. Workflow and Chatflow tasks accept scalar inputs only.

For a Dify Agent, select **Allow the supervisor to send authorized task files to this Agent** (`allow_attachment`) before publishing. The supervisor can pass an authorized version from the same task tree as a message `attachment`, as a named `file` input such as `{"report":{"file_id":"…","version":2}}`, or as a list of versions for `file-list`. If a required file is missing, select the version in the waiting task and confirm to resume that step. Earlier steps stay complete. Access, version and app limits are checked before delivery. If a check or upload fails, the message is withheld.

For a Dify Agent, the task text is the message. A field named `inputs.query` stays separate. Assign the specialist directly or delegate a task with matching input names. An autonomous supervisor uses matching goal inputs first, then fields it selected from authorized results, then app defaults. The task records each source in `input_sources`. No opening message is inserted. If a required field is missing, only that task waits. As the initiator, open the task, fill in the requested fields and confirm. CubePlex checks the form and results again before sending and keeps completed steps.

Test a Workflow or Chatflow Worker again to compare its fields with the previous check. The editor marks added, changed and removed fields. Map remote names to local fields, add descriptions for missing inputs, then save and test again.

Before sending, the worker checks required fields and types. A number can be `0` and a checkbox can be `false`. The supervisor can select individual values from authorized results in the same goal. The worker checks these sources again before submission and records the recipient and field origins in the task’s external status. Supply any remaining required fields in the task.

Expand **Workflow events** to see the latest 512 public events, including node IDs, status and elapsed time when supplied. Times show when CubePlex received each event. If Dify sends no node events, no node progress appears. The final result retains the structured Workflow output.

| Binding | Published app | Input and result |
| --- | --- | --- |
| `workflow` | Workflow | Map remote names to local names, e.g. `{"question":"query","limit":"n"}`. Unmapped names stay unchanged. `query` defaults to the message. Send `{"n":0}` in `inputs`. Text, numbers, booleans and options must match the current form. Unknown fields, invalid types, lengths or options block `/workflows/run`. |
| `chatflow` | Chatflow (`advanced-chat`) | Sends the delegated question as `query` and validated custom fields as `inputs` to `/chat-messages`. When a workflow starts, the worker waits for both the reply and a successful workflow end. |
| `agent` | Agent (`agent`) | Uses `/chat-messages`. A final full answer replaces the streamed fragments. |

For either chat binding, use `continue_task_id` after a successful reply. The worker reuses the remote user and conversation. Independent delegations start separate sessions even with identical task names. Expand **Workflow events** to follow nodes, reported tool starts and answer progress. The card omits tool arguments, drafts and thinking blocks, and displays only the final reply after replacements. [Stream errors](https://docs.dify.ai/en/api-reference/guides/streaming) can arrive after HTTP 200. A broken stream or a stop receipt alone leaves the remote outcome `unknown`. No partial answer becomes a result.

Check the optional `reason` in the external task status. For `dify_credentials`, check the app key and Dify's access restrictions. For `dify_binding`, check the API base, app mode, input name, required fields and length. For `dify_quota`, check Dify and its model provider's quota. For `dify_concurrency`, check current load. For `dify_provider`, `dify_model` or `dify_completion`, check the published app's model settings. The API returns only recognized categories from [Dify errors](https://docs.dify.ai/en/api-reference/guides/errors). Inspect the provider's run history for details.

To test with an independent worker, use three dedicated read-only apps, a Workflow accepting a text field named `url` and two chat apps without required fields. Use a Chatflow that runs long enough to cancel. Store the app keys in a private UTF-8 file outside the repository. Start each line with `dify workflow`, `dify chatflow` or `dify agent`, followed by a colon and the key. Configure a separate Redis broker in `multi_agent.broker_url` for the test environment.

Set `CUBEPLEX_TEST_DIFY_ENDPOINT` to the private API URL ending in `/v1` and `CUBEPLEX_TEST_DIFY_KEY_FILE` to the test key file. The Workflow receives `offline-test`.

From `backend/`, run `uv run pytest -m real_llm tests/e2e/test_dify_worker.py --no-cov`. Without an explicit key file, the tests are skipped.

### Check a local A2A test server

Point `CUBEPLEX_TEST_A2A_ENDPOINT` at a dedicated private A2A 1.0 JSON-RPC echo server. Its Agent Card must advertise the same URL.

Configure an isolated `multi_agent.broker_url` and run `uv run pytest tests/e2e/test_a2a_loopback.py --no-cov` from `backend/`.

The test starts its own worker. It checks that CubePlex refuses and audits an unsupported attachment locally, then sends four commands. It assembles the three parts of `/stream`, continues with `/long` in the same A2A context under a new task ID and reads the long result by reference. It also checks rejection with `/error` and cancels `/delay 30` as soon as the remote task ID arrives. This verifies protocol continuity without relying on model memory.

### Use Hermes on an isolated network

For a follow-up, pass the completed task's `continue_task_id` under the same goal, user and specialist. If the gateway reports a profile that differs from the specialist’s configured `remote_profile`, CubePlex blocks submission. CubePlex starts a fresh session for an independent goal or when the gateway does not advertise `X-Hermes-Session-Id` as its continuity header.

Check `GET /tasks/{task_id}/external` in the workspace API. After acceptance, `workflow_events` records the wait and elapsed milliseconds. Gateways advertising tool progress over SSE also show tool starts and completions without arguments or drafts. If the stream drops, CubePlex queries the original run ID and checks the session before delivering the result. A stop acknowledgment alone does not confirm cancellation.

Run the [Hermes API Server](https://hermesagent.com/docs/user-guide/features/api-server) as a separate process. The Desktop app alone does not guarantee that the Runs API is listening. For offline use, point Hermes and its auxiliary models at local providers, disable network tools and cloud fallbacks, and block outbound internet access. A loopback gateway can still use a cloud model if its profile allows it.

Use a dedicated private gateway URL for each remote Profile and supply its `API_SERVER_KEY`. The worker appends `/v1`. The gateway route selects the Profile. If capabilities report a different profile, the worker refuses to send. If no profile is reported, verify the route with the gateway administrator. A local Profile name cannot verify a remote selection.

The worker requires authenticated submission and status lookup in `GET /v1/capabilities`. It sends a stable operation key when supported, follows advertised run events and checks the original run and session before publishing final text. A stream timeout falls back to status lookup. A missing submission response leaves the outcome unknown. A stop acknowledgment alone cannot confirm cancellation. Use `continue_task_id` for a later turn. This integration does not forward live steering, approvals, attachments, intermediate text or tool output. Unconsumed `pending_steer` requires reconciliation.

#### Check the gateway with a slow test model

Use a fresh `HERMES_HOME` and working directory in an offline test environment. Keep the personal Desktop profile separate. The example uses two free ports and two different, freshly generated secrets. Start the backend test services, configure a separate Redis broker in `multi_agent.broker_url`, and follow these steps from `backend/`.

1. Set `HERMES_MODEL_API_KEY` in the model process and start `uv run python scripts/dev/hermes_test_model.py --port 18643`. This loopback fixture simulates the model, including a 22-second delay. It does not load Qwen weights.
2. In the new Hermes profile's `.env`, set `API_SERVER_ENABLED=true`, `API_SERVER_HOST=127.0.0.1`, `API_SERVER_PORT=18642`, the same `HERMES_MODEL_API_KEY`, and a separate `API_SERVER_KEY`. Save this profile's `config.yaml` and start `hermes gateway run` from the isolated directory.

   ```yaml
   model:
     provider: custom
     default: Qwen3.8-27B-w8a8
     base_url: http://127.0.0.1:18643/v1
     api_mode: chat_completions
     api_key: ${HERMES_MODEL_API_KEY}
     context_length: 65536
   platform_toolsets:
     api_server: []
   ```

3. Expose the gateway through an isolated private HTTPS reverse proxy. In the test process, set `CUBEPLEX_TEST_HERMES_ENDPOINT=https://hermes-test.internal.example` and set `CUBEPLEX_TEST_HERMES_KEY` to the gateway key. Run `uv run pytest tests/e2e/test_hermes_gateway.py --no-cov`. The test starts a separate Celery worker and checks continuation, refusal, cancellation and recovery after a one-second stream timeout against the real gateway. Stop the gateway and test model and discard the temporary profile and keys afterward.

## Tips

- **Use pinning for active projects.** Pin conversations you return to frequently so they stay visible regardless of how many new chats you start.
- **One topic per conversation.** The agent uses the full conversation history as context. Mixing unrelated topics in one thread dilutes that context and may produce less relevant responses.
- **Steer instead of stopping.** If the agent is heading in the wrong direction, steer it with a follow-up message rather than stopping and restarting. This preserves the context the agent has already built up.
- **Check the thinking block.** When reasoning is enabled, expand the thinking block to understand how the agent arrived at its answer. This is especially useful for complex tasks.

## Autonomous execution limits

Each task card shows queue, execution and user wait times for the current attempt, plus execution time left for the goal. Each attempt can execute for 15 minutes. The goal can execute for 30 minutes across attempts. Overlapping branches count once, including time waiting for a remote operation to respond. Restarting a worker does not reset the clocks. The active timer updates every second until its deadline. Older attempts without recorded times show “Timing unavailable”.

A full queue rejects new requests with HTTP 429. Accepted work waits up to 15 minutes per queue period. Each question or approval allows 24 hours. Expired answers are rejected and a write requires fresh confirmation. After three decisions without new evidence, steps or delivery, review completed results and retry where available. A retry cannot replenish the goal budget. Start a new goal when that budget is exhausted.
