import { useTranslations } from 'next-intl'
import type { useAgentTarget } from '@/hooks/useAgentTarget'
import { Button } from '@/components/ui/button'

export function AgentPicker({
  picker,
  disabled,
}: {
  picker: ReturnType<typeof useAgentTarget>
  disabled: boolean
}) {
  const t = useTranslations('specialists')
  const { target, agents, instances, select, blocked, error } = picker
  const style = 'max-w-full rounded-md border bg-background px-2 py-1 text-sm'
  return (
    <fieldset disabled={disabled} className="flex min-w-0 flex-wrap items-center gap-2 pb-2">
      <select
        aria-label={t('role')}
        className={style}
        value={target?.agent_id ?? ''}
        onChange={(e) =>
          select(e.target.value ? { agent_id: e.target.value, instance_policy: 'auto' } : undefined)
        }
      >
        <option value="">{t('supervisor')}</option>
        {target && !agents.some((a) => a.id === target.agent_id) && (
          <option disabled value={target.agent_id}>
            {t('unavailable')}
          </option>
        )}
        {agents.map((a) => (
          <option key={a.id} value={a.id}>
            @{a.name}
            {a.kind === 'external' && ' · ' + t('externalTarget')}
          </option>
        ))}
      </select>
      {target && (
        <select
          aria-label={t('instance')}
          className={style}
          value={target.recipient_instance_id ?? target.instance_policy}
          onChange={(e) => {
            const value = e.target.value
            select(
              value === 'auto' || value === 'new'
                ? { agent_id: target.agent_id, instance_policy: value }
                : {
                    agent_id: target.agent_id,
                    instance_policy: 'reuse',
                    recipient_instance_id: value,
                  },
            )
          }}
        >
          <option value="auto">{t('auto')}</option>
          <option value="new">{t('new')}</option>
          {target.recipient_instance_id && blocked && (
            <option disabled value={target.recipient_instance_id}>
              {t('unavailable')}
            </option>
          )}
          {instances.map((i) => (
            <option key={i.id} value={i.id}>
              {t('reuse', { id: i.id })}
            </option>
          ))}
        </select>
      )}
      {(blocked || error) && (
        <>
          <span role="alert" className="text-sm text-destructive">
            {t('unavailable')}
          </span>
          <Button type="button" variant="outline" size="sm" onClick={() => void picker.refresh()}>
            {t('retry')}
          </Button>
        </>
      )}
    </fieldset>
  )
}
