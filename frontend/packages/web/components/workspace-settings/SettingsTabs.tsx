'use client'

import { useWorkspaceStore } from '@cubeplex/core'
import Link from 'next/link'
import { useTranslations } from 'next-intl'
import { cn } from '@/lib/utils'

interface SettingsTabsProps {
  wsId: string
  active: string
}

const TABS = [
  { tab: 'workspace', labelKey: 'navPersona' },
  { tab: 'agents', labelKey: 'navAgents' },
  { tab: 'im', labelKey: 'navIm' },
  { tab: 'memory', labelKey: 'navMemory' },
  { tab: 'sandboxEnv', labelKey: 'navSandboxEnv' },
  { tab: 'members', labelKey: 'navMembers' },
  { tab: 'shares', labelKey: 'navShares' },
  { tab: 'sandboxes', labelKey: 'navSandboxes' },
] as const

/**
 * Horizontal tab bar for the workspace settings page. The page renders one
 * panel per `?tab=` value; without this bar the sibling tabs are invisible
 * (the sidebar deep-links straight into individual tabs).
 */
export function SettingsTabs({ wsId, active }: SettingsTabsProps): React.ReactElement {
  const admin = useWorkspaceStore((s) => s.workspaces.find((w) => w.id === wsId)?.role === 'admin')
  const t = useTranslations('wsSettings')
  return (
    <nav
      aria-label={t('settingsLabel')}
      className="flex shrink-0 items-center overflow-x-auto whitespace-nowrap gap-1 border-b border-border/70 px-6"
    >
      {TABS.filter((item) => item.tab !== 'agents' || admin).map(({ tab, labelKey }) => (
        <Link
          key={tab}
          href={`/w/${wsId}/settings?tab=${tab}`}
          aria-current={active === tab ? 'page' : undefined}
          className={cn(
            '-mb-px border-b-2 px-3 py-2.5 text-sm transition-colors',
            active === tab
              ? 'border-primary font-medium text-foreground'
              : 'border-transparent text-muted-foreground hover:border-border hover:text-foreground',
          )}
        >
          {t(labelKey)}
        </Link>
      ))}
    </nav>
  )
}
