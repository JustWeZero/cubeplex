---
sidebar_position: 1
title: Quick Start
description: Get from zero to your first CubePlex AI conversation in a few minutes.
---

import Tabs from '@theme/Tabs';
import TabItem from '@theme/TabItem';

# Quick Start

Get from zero to your first AI conversation in a few minutes.

## 1. Create your account

<Tabs groupId="deploy-mode">
<TabItem value="self-hosted" label="Self-hosted" default>

If CubePlex isn't installed yet, see the [Deployment guide](../deployment/overview.md) first.

Open `/setup` to initialize a new single-tenant installation. After setup, the same address returns you to the home page or sign-in. Clearing browser cookies never reopens setup.

:::info Screenshot placeholder
Capture the initial setup form with empty key, password and verification fields. Save as `/img/getting-started/initial-setup.png`.
:::

1. Open the address your administrator provided. Single-tenant installations require initial setup before registration or first-time SSO account creation.
2. The installer enters the organization name and slug, public workspace name, owner name, email and password. Production also requires the one-time key delivered separately at installation. If email verification is enabled, enter the code from your inbox.
3. Setup signs in the sole organization owner, who also administers the public workspace. If the session fails, sign in with the account you just created. If you registered on an earlier version and never finished onboarding, sign in first to resume setup.
4. Other users join according to the organization's registration or invitation rules. If an existing organization loses its owner, contact your operator for recovery. Setup stays closed.

</TabItem>
<TabItem value="cloud" label="Cloud">

CubePlex Cloud is coming soon. Until it is available, install CubePlex self-hosted and create your account there (see the **Self-hosted** tab).

</TabItem>
</Tabs>

## 2. Select a model

Before chatting, make sure at least one AI model is available.

- **Org owners/admins**: Open the **Admin** area and go to **Models > Model Providers**. Add a provider (e.g., Anthropic, OpenAI) with your API key, then enable the models you want your team to use.
- **Members**: You will see whichever models your admin has enabled. No setup needed.

## 3. Start a conversation

1. Click **New conversation** (or press the keyboard shortcut shown in the sidebar).
2. Pick a model from the model selector at the top of the chat input.
3. Type a message and press **Send**.

The agent responds with text, and may also produce tool calls, code execution results, or artifacts depending on the model and available tools.

![CubePlex conversation with the model selector and attachment control](/img/getting-started/first-conversation.png)

### Try attaching a file

Click the attachment icon in the chat input to upload a document, image, or code file. The agent will incorporate the file content into its response.

### Try an artifact

Ask the agent to create something concrete — for example:

> Write a Python script that converts CSV to JSON.

If the agent generates a deliverable, it appears as an **artifact**. When you are viewing that conversation, the preview panel opens automatically after the artifact is saved so you can inspect it immediately. You can also open any artifact from its card in the chat.

## 4. Explore further

You now have a working CubePlex setup. Here is where to go next:

- [Core Concepts](./core-concepts.md) — Understand conversations, skills, memory, MCP tools, and automation.
- [Workspace Setup](./workspace-setup.md) — Invite team members and configure workspace settings.
- [Conversations guide](../guides/conversations/basics.md) — Deep dive into chat features.
- [Skills guide](../guides/skills/overview.md) — Install skills to extend your agent.
