'use client'

import { use, useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'next/navigation'
import {
  answerWorkerQuestion,
  cancelActiveRun,
  createApiClient,
  type Conversation,
  useArtifactStore,
  useAuthStore,
  useConversationStore,
  useMessageStore,
  usePanelStore,
} from '@cubeplex/core'
import { useTranslations } from 'next-intl'
import { toast } from 'sonner'
import { ExecutionTasks } from '@/components/chat/ExecutionTasks'
import { AskUserCard } from '@/components/chat/AskUserCard'

import { thinkingFromReasoning } from '@/lib/reasoning-control'
import {
  consumeLocallyCreatedConversation,
  getPresetSelectionStore,
} from '@/lib/stores/preset-selection'

import { useSuperagents } from '@/hooks/useSuperagents'
import { AppShell } from '@/components/layout/AppShell'
import { MessageList } from '@/components/chat/MessageList'
import { ConversationTaskProgress } from '@/components/chat/TaskProgressStrip'
import { ArtifactGallery } from '@/components/chat/ArtifactGallery'
import { SingleRun } from '@/components/agents/SingleRun'
import { InputBar } from '@/components/layout/InputBar'
import { ErrorState } from '@/components/shared/ErrorState'

export default function ChatPage({ params }: { params: Promise<{ wsId: string; id: string }> }) {
  const t = useTranslations('conversationPage')
  const { wsId, id: conversationId } = use(params)
  const userId = useAuthStore((s) => s.user?.id)
  const setActive = useConversationStore((s) => s.setActive)
  const setViewingConversation = useConversationStore((s) => s.setViewingConversation)
  const setActiveTopic = useConversationStore((s) => s.setActiveTopic)
  const conversations = useConversationStore((s) => s.conversations)
  const loadArtifacts = useArtifactStore((s) => s.loadArtifacts)
  const search = useSearchParams()
  const focusArtifactId = search.get('artifact')
  const taskId = search.get('task_id') ?? undefined
  const instanceId = search.get('instance_id') ?? undefined
  const [status, setStatus] = useState<'loading' | 'ok' | 'notfound' | 'forbidden'>('loading')
  // The conversation whose stored model selection has been synced into the
  // composer. Derived `modelSyncPending` blocks new-turn sends until the open
  // conversation's setting has loaded, so a send right after a conversation
  // switch can't ship the previous conversation's model. Tracked as an id (set
  // only in the async callback) rather than a boolean toggled in the effect
  // body, which would be a synchronous setState-in-effect.
  const [syncedConvId, setSyncedConvId] = useState<string | null>(null)
  const execution = useMessageStore((s) => s.executions[conversationId])
  const [host, setHost] = useState<HTMLDivElement | null>(null)
  const [selectedRoot, setSelectedRoot] = useState('')
  const [metadata, setMetadata] = useState<Conversation>()
  const bound = metadata?.id === conversationId ? metadata : undefined
  const { assistants, ready, error } = useSuperagents(bound?.superagent_id ? wsId : undefined)
  const assistant = assistants.find((a) => a.id === bound?.superagent_id)
  const modelSyncPending = syncedConvId !== conversationId

  const client = useMemo(() => {
    const c = createApiClient('')
    c.setWorkspaceId(wsId)
    return c
  }, [wsId])

  useEffect(() => {
    usePanelStore.getState().close()
    setActive(conversationId)
    // Chat-surface focus (auto-open previews, etc.). Distinct from activeId,
    // which also covers sidebar highlight and home draft creation.
    setViewingConversation(conversationId)
    // Clear unread at the focus boundary (not inside conversationStore.setActive
    // — that would create a messageStore ↔ conversationStore import cycle).
    useMessageStore.getState().clearUnread(conversationId)
    // Clear the previous conversation's topic anchor until this one's
    // metadata resolves below — avoids the sidebar auto-expanding the wrong
    // topic during a switch.
    setActiveTopic(null)
    // Snapshot the composer selection at open time. A late response (the user
    // switched conversations before this fetch resolved) is dropped via
    // `cancelled`; an edit the user made while the fetch was in flight is
    // respected by the `before` equality check below — neither gets clobbered
    // by this conversation's stored setting.
    let cancelled = false
    const opened = getPresetSelectionStore(wsId).getState()
    const before = { modelKey: opened.modelKey, thinking: opened.thinking }
    // Kick off all three initial loads in parallel — the conversation
    // metadata fetch, the artifacts list, and the messages bootstrap.
    // Previously the bootstrap (the largest payload by far) didn't start
    // until <MessageList> mounted in its own useEffect.
    const stream = new AbortController()
    // A reload can mount the page before /auth/me has hydrated the session.
    if (userId)
      void useMessageStore
        .getState()
        .watchConversation(client, conversationId, stream.signal, {
          task_id: taskId,
          instance_id: instanceId,
        })
        .then((result) => {
          if (!cancelled && result === 'forbidden') {
            setStatus('forbidden')
            cancelled = true
          }
        })
    loadArtifacts(client, conversationId)
    ;(async () => {
      const res = await client.get(`/api/v1/conversations/${conversationId}`)
      if (cancelled) return
      if (res.status === 404) setStatus('notfound')
      else if (res.status === 403) setStatus('forbidden')
      else if (res.ok) {
        setStatus('ok')
        // Sync the composer to this conversation's stored model setting, once
        // per open/switch (the effect is keyed by conversationId). Skip it for a
        // conversation we just created locally — the composer already holds the
        // user's choice and the first send's model_setting write may not have
        // committed yet (a server read here would reset the picker to default).
        try {
          const convo = (await res.json()) as Conversation
          if (cancelled) return
          // Anchor the sidebar to this conversation's topic so it can
          // auto-expand even when the conversation is outside the flat list.
          setMetadata(convo)
          setActiveTopic(convo.topic_id ?? null)
          if (!convo.multi_agent && !consumeLocallyCreatedConversation(conversationId)) {
            const store = getPresetSelectionStore(wsId).getState()
            if (store.modelKey === before.modelKey && store.thinking === before.thinking) {
              store.setModelKey(convo.model_key ?? null)
              store.setThinking(thinkingFromReasoning(convo.reasoning))
            }
          }
        } catch {
          // Best-effort: a malformed body just leaves the persisted default.
        } finally {
          if (!cancelled) setSyncedConvId(conversationId)
        }
      } else setStatus('notfound')
    })()
    return () => {
      cancelled = true
      stream.abort()
      // Leaving this conversation (new chat, another chat, or another
      // workspace page) must not leave the previous chat's rail open.
      usePanelStore.getState().close()
      // Leaving the chat page must not leave activeId stuck on this
      // conversation — otherwise stream terminalization thinks the user is
      // still "present" on settings / home / another panel.
      if (useConversationStore.getState().activeId === conversationId) {
        setActive(null)
      }
      if (useConversationStore.getState().viewingConversationId === conversationId) {
        setViewingConversation(null)
      }
    }
  }, [
    conversationId,
    client,
    wsId,
    setActive,
    setViewingConversation,
    setActiveTopic,
    loadArtifacts,
    taskId,
    instanceId,
    userId,
  ])

  // Arriving from the artifacts library with `?artifact=<id>` auto-opens that
  // artifact's preview. Runs after the reset effect above (declaration order),
  // so it isn't clobbered by its close(); the panel fills in once loadArtifacts
  // populates the store.
  useEffect(() => {
    if (focusArtifactId) {
      usePanelStore.getState().openArtifact(conversationId, focusArtifactId)
    }
  }, [conversationId, focusArtifactId])

  // Tab hidden while on this conversation can mark unread on stream end; clear
  // again when the user returns to a visible tab still showing this chat.
  useEffect(() => {
    const onVisibility = (): void => {
      if (document.visibilityState === 'visible') {
        useMessageStore.getState().clearUnread(conversationId)
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [conversationId])

  if (status === 'notfound') {
    return (
      <ErrorState
        title={t('notFoundTitle')}
        description={t('notFoundBody')}
        backHref={`/w/${wsId}`}
        backLabel={t('notFoundBack')}
      />
    )
  }
  if (status === 'forbidden') {
    return (
      <ErrorState
        title={t('noAccessTitle')}
        description={t('noAccessBody')}
        backHref="/workspaces"
        backLabel={t('noAccessBack')}
      />
    )
  }

  const currentConvo = conversations.find((c) => c.id === conversationId)

  async function resolveQuestion(request: () => Promise<unknown>) {
    try {
      await request()
    } catch (error) {
      toast.error(t('questionFailed'))
      throw error
    } finally {
      await useMessageStore.getState().loadMessages(client, conversationId, {
        force: true,
        preserveOtherConversationStream: true,
      })
    }
  }

  return (
    <AppShell
      headerTitle={currentConvo?.title}
      conversationId={conversationId}
      executionHost={execution ? setHost : undefined}
    >
      <ArtifactGallery conversationId={conversationId} />
      <MessageList
        conversationId={conversationId}
        execution={execution}
        onDetails={(root) => {
          setSelectedRoot(root)
          usePanelStore.setState({ view: { type: 'execution', conversationId } })
        }}
        renderApproval={(approval) =>
          approval.payload?.kind === 'ask' ? (
            <AskUserCard
              key={approval.approval_id}
              pending={{
                question_id: approval.question_id,
                questions: approval.payload.questions,
                run_id: approval.run_id,
                timeout_seconds: null,
                requestedAt: 0,
              }}
              onSubmit={(answers) =>
                resolveQuestion(() =>
                  answerWorkerQuestion(
                    client,
                    conversationId,
                    approval,
                    answers,
                    `web:${approval.approval_id}`,
                  ),
                )
              }
              onCancel={() =>
                resolveQuestion(() => cancelActiveRun(client, conversationId, approval.run_id))
              }
            />
          ) : null
        }
      />
      <div className="relative z-10 bg-background px-4">
        {execution && host && (
          <ExecutionTasks
            assistant={assistant}
            key={JSON.stringify([conversationId, selectedRoot])}
            initialRoot={selectedRoot}
            host={host}
            execution={execution}
            workspaceId={wsId}
            client={client}
            conversationId={conversationId}
            renderApproval={() => null}
          />
        )}
        <ConversationTaskProgress conversationId={conversationId} />
        <div className="py-3">
          {bound?.single_run ? (
            <SingleRun
              key={conversationId}
              form={bound.single_run}
              hasTask={!!execution?.tasks?.length}
              submit={(content, inputs) =>
                useMessageStore.getState().send(client, conversationId, content, [], [], {
                  multiAgent: true,
                  inputs,
                })
              }
            />
          ) : (
            <InputBar
              assistantLoading={!bound || (!ready && !error)}
              key={JSON.stringify([conversationId, userId])}
              assistant={assistant}
              directAgentId={bound?.direct_agent_id}
              agentForm={bound?.agent_form}
              memberModel={bound?.member_model}
              multiAgent={bound?.multi_agent ?? !!execution}
              conversationId={conversationId}
              modelSyncPending={modelSyncPending}
            />
          )}
        </div>
      </div>
    </AppShell>
  )
}
