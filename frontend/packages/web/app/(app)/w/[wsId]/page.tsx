'use client'

import Link from 'next/link'
import { useSuperagents } from '@/hooks/useSuperagents'
import { use, useState, useCallback, useEffect } from 'react'
import { useRouter, useSearchParams } from 'next/navigation'
import { useTranslations } from 'next-intl'
import {
  type AgentTarget,
  type DirectModel,
  useWorkspaceStore,
  useAuthStore,
  createApiClient,
  useAttachmentStore,
  useConversationStore,
  useMessageStore,
  usePanelStore,
} from '@cubeplex/core'
import { AppShell } from '@/components/layout/AppShell'
import { InputBar } from '@/components/layout/InputBar'
import { PromptCards } from '@/components/chat/PromptCards'
import { CubePlexLogo } from '@/components/brand/CubePlexLogo'
import { reasoningFromThinking } from '@/lib/reasoning-control'
import {
  getPresetSelectionStore,
  markConversationLocallyCreated,
  validatedModelKey,
} from '@/lib/stores/preset-selection'

export default function WorkspaceHomePage({
  params,
}: {
  params: Promise<{ wsId: string }>
}): React.ReactElement {
  const { wsId } = use(params)
  const user = useAuthStore((s) => s.user?.id)
  const startAssistant = useSearchParams().get('multi_agent') === 'true'
  return (
    <Home
      key={JSON.stringify([wsId, user, startAssistant])}
      wsId={wsId}
      startAssistant={startAssistant}
    />
  )
}

function Home({ wsId, startAssistant }: { wsId: string; startAssistant: boolean }) {
  const t = useTranslations('home')
  const admin = useWorkspaceStore((s) => s.workspaces.find((w) => w.id === wsId)?.role === 'admin')
  const { assistants, ready, error, refresh } = useSuperagents(wsId)
  const [selected, setSelected] = useState<string | null>(startAssistant ? null : '')
  // Pin the initial selection even if the workspace default changes while composing.
  if (selected === null && ready && !error && assistants.length) {
    setSelected((assistants.find((a) => a.is_default) ?? assistants[0]).id)
  }
  const assistantId = selected ?? ''
  const assistant = assistants.find((a) => a.id === assistantId)
  const [busy, setBusy] = useState(false)
  const [sending, setSending] = useState(false)
  const router = useRouter()
  const multiAgent = !!assistantId || (startAssistant && selected === null)
  const [unavailable, setUnavailable] = useState(false)
  const { create: createConversation, rename: renameConversation } = useConversationStore()
  const send = useMessageStore((s) => s.send)
  const [draftConvId, setDraftConvId] = useState<string | null>(null)

  // New chat (sidebar / composer) lands here. Conversation pages close the
  // rail on mount; this route must too, or a tool/artifact/sandbox panel from
  // the previous chat stays open.
  useEffect(() => {
    usePanelStore.getState().close()
  }, [])

  const ensureConversation = useCallback(async (): Promise<string> => {
    if (draftConvId) return draftConvId
    const client = createApiClient('')
    client.setWorkspaceId(wsId)
    if (multiAgent && !assistant) throw new Error(t('multiAgentUnavailable'))
    setBusy(true)
    setSelected(assistantId)
    const convo = await createConversation(client, '', {
      draft: true,
      ...(multiAgent ? { multiAgent, superagentId: assistantId } : {}),
    })
      .catch((error: unknown) => {
        if (multiAgent) setUnavailable(true)
        throw error
      })
      .finally(() => setBusy(false))
    useConversationStore.setState({ activeId: convo.id })
    setDraftConvId(convo.id)
    return convo.id
  }, [draftConvId, wsId, createConversation, multiAgent, assistant, assistantId, t])

  const handleSubmit = async (
    content: string,
    _files: File[],
    target?: AgentTarget,
    model?: DirectModel,
  ): Promise<void> => {
    const client = createApiClient('')
    client.setWorkspaceId(wsId)
    try {
      // The home page bypasses InputBar's normal send path. Fail closed only
      // once the presets endpoint has confirmed there are no usable choices.
      const currentSelection = getPresetSelectionStore(wsId).getState()
      if (
        !multiAgent &&
        currentSelection.presetFetchStatus === 'ready' &&
        currentSelection.presets.length === 0
      ) {
        return
      }
      setSending(true)
      const convId = await ensureConversation()

      const stagingItems = useAttachmentStore.getState().staging[convId] ?? []
      const attachedIds = useAttachmentStore.getState().attachedIds(convId)
      if (!content.trim() && attachedIds.length === 0) return

      // Snapshot attachment metadata so the optimistic user message renders
      // attachments above the bubble during streaming, matching the
      // post-refresh layout where MessageList reads them from history.
      const optimisticAttachments = stagingItems
        .filter((u) => u.status === 'done' && u.serverFile)
        .map((u) => {
          const f = u.serverFile!
          return {
            file_id: f.id,
            filename: f.filename,
            kind: f.kind,
            size_bytes: f.size_bytes,
            width: f.width,
            height: f.height,
            thumbnail_url: f.thumbnail_url,
            download_url: f.download_url,
          }
        })

      // Only stamp a placeholder title for files-only submissions. When the
      // user typed text, leave title empty so the backend's generate-title
      // service can produce an LLM title — preempting it here would trip
      // the "already-titled" gate in conversation_title.py and silently
      // skip auto-generation.
      if (!content.trim() && attachedIds.length > 0) {
        await renameConversation(client, convId, 'Files').catch((err) => {
          console.error('Failed to set conversation title:', err)
        })
      }

      // Mirror InputBar.handleSubmit: the composer's preset + thinking choice
      // is a per-message field, so the home page's first-send path must read
      // and forward it too. Without this, the first message after opening a
      // new conversation always shipped as `thinking: "off"` regardless of
      // the dropdown — subsequent sends went through InputBar's own handler
      // and looked correct, which made the bug look like "the model picked
      // a different mode between turns."
      const selection = getPresetSelectionStore(wsId).getState()
      const sendOptions = multiAgent
        ? { multiAgent, ...(target ? { target } : { model }) }
        : {
            model_key: validatedModelKey(selection),
            reasoning: reasoningFromThinking(selection.thinking),
          }
      const sent = send(client, convId, content, attachedIds, optimisticAttachments, sendOptions)
      if (multiAgent) await sent
      else
        sent.catch((err) => {
          console.error('Failed to send message:', err)
        })
      useAttachmentStore.getState().clear(convId)
      useAttachmentStore.getState().markSkipHydrate(convId)
      // The composer already holds the user's choice for this brand-new
      // conversation; tell the conversation page to skip its open-sync so a
      // not-yet-committed model_setting read doesn't reset the picker.
      if (!multiAgent) markConversationLocallyCreated(convId)
      router.push(`/w/${wsId}/conversations/${convId}`)
    } catch (err) {
      console.error('Failed to create conversation:', err)
      // Rethrow so InputBar's handleSubmit doesn't clear the composer on a
      // failed send — the user's message would otherwise silently vanish.
      throw err
    } finally {
      setSending(false)
    }
  }

  return (
    <AppShell headerVariant="minimal" conversationId={draftConvId ?? undefined}>
      <div className="flex-1 flex flex-col items-center justify-center gap-8 px-4 pb-12">
        <div className="max-w-full text-center">
          <CubePlexLogo className="mb-3" markClassName="size-11" wordmarkClassName="text-2xl" />
          <p className="text-sm text-muted-foreground">
            {multiAgent ? t('multiAgent') : t('subtitle')}
          </p>
          <select
            aria-label="SuperAgent"
            disabled={busy || sending}
            className="mt-3 max-w-full rounded-md border bg-background p-2 text-sm"
            value={selected ?? 'pending'}
            onChange={(e) => {
              setSelected(e.target.value)
              setDraftConvId(null)
              setUnavailable(false)
            }}
          >
            {selected === null && (
              <option value="pending" disabled>
                SuperAgent
              </option>
            )}
            <option value="">{t('regular')}</option>
            {assistantId && !assistant && (
              <option disabled value={assistantId}>
                {t('multiAgentUnavailable')}
              </option>
            )}
            {assistants.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </select>
          {error || unavailable || (assistantId && !assistant) ? (
            <button
              type="button"
              className="block text-sm text-destructive"
              onClick={() =>
                void refresh().then(
                  () => setUnavailable(false),
                  () => setUnavailable(true),
                )
              }
            >
              {t('multiAgentUnavailable')}
            </button>
          ) : (
            ready &&
            !assistants.length && (
              <p className="mt-2 text-sm text-muted-foreground">
                {admin ? (
                  <Link className="underline" href={'/w/' + wsId + '/agents/new-supervisor/edit'}>
                    {t('createAssistant')}
                  </Link>
                ) : (
                  t('emptyAssistants')
                )}
              </p>
            )
          )}
        </div>
        {/* Home composer stays the pre-widen max-w-2xl; conversation pages use
            the wider CHAT_COLUMN_CLASS from InputBar itself. */}
        <div className="w-full max-w-2xl">
          <InputBar
            isLoading={busy}
            key={assistantId}
            assistant={assistant}
            multiAgent={multiAgent}
            conversationId={draftConvId ?? undefined}
            onCreateConversation={ensureConversation}
            onSubmit={handleSubmit}
          />
        </div>
        <PromptCards />
      </div>
    </AppShell>
  )
}
