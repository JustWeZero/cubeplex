import { useTranslations } from 'next-intl'

export interface Outcome {
  state: string
  reason?: string
}

export function ExternalOutcome({ data }: { data: Outcome }) {
  const t = useTranslations('executionTasks.delivery')
  const label = () => {
    if (data.state === 'unknown') return t('unknown')
    if (data.state === 'cancelled') return t('cancelled')
    if (data.state === 'success') return t('finished')
    if (data.state === 'pending') return t('notSent')
    switch (data.reason) {
      case 'dify_file':
        return t('fileInput')
      case 'dify_input':
      case 'dify_binding':
        return t('invalidInputs')
      case 'dify_credentials':
      case 'dify_access':
        return t('authentication')
      case 'dify_quota':
      case 'dify_concurrency':
        return t('capacity')
      case 'dify_model':
      case 'dify_provider':
      case 'dify_completion':
        return t('model')
      case 'dify_session':
        return t('session')
      default:
        return data.state === 'rejected' ? t('rejected') : t('stopped')
    }
  }
  return <p role="status">{label()}</p>
}
