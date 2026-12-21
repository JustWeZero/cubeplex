import type { ReasoningControl } from './events'

export interface AgentFileLimits {
  allowed_file_types?: string[] | null
  allowed_file_extensions?: string[] | null
  allowed_file_upload_methods?: string[] | null
}

export interface Conversation {
  id: string
  title: string
  multi_agent?: boolean
  superagent_id?: string | null
  direct_agent_id?: string | null
  single_run?: {
    protocol: 'workflow' | 'a2a' | 'hermes'
    submitted?: boolean
    fields: Record<
      string,
      {
        type: 'string' | 'number' | 'boolean'
        required: boolean
        description?: string
        max_length?: number
        enum?: string[]
      }
    >
  } | null
  agent_form?: {
    name: string
    avatar: string
    description: string
    opening_statement?: string
    suggested_questions?: string[]
    file_upload?: (AgentFileLimits & { enabled: boolean; number_limits?: number }) | null
    system_parameters?: Record<string, number> | null
    user_input_form: Record<
      string,
      AgentFileLimits & {
        variable: string
        label?: string
        required: boolean
        default?: unknown
        options?: string[]
        max_length?: number
        hide?: boolean
      }
    >[]
  } | null
  member_model?: import('../api/superagentModels').DirectModel | null
  is_pinned: boolean
  topic_id?: string | null
  is_group_chat: boolean
  created_at: string
  updated_at: string
  /**
   * The user's last-sent model selection for this conversation (a tier name
   * or custom label). ``null`` means no explicit choice — use the workspace
   * default. Server-stored so the composer can restore it cross-device.
   */
  model_key: string | null
  /** The user's last-sent reasoning control for this conversation. */
  reasoning: ReasoningControl | null
}
