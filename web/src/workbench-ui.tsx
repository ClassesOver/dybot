import type { ReactNode } from 'react'

export type PillTone = 'passed' | 'failed' | 'warn' | 'running' | 'neutral' | 'accent'

export function StatusPill({
  tone = 'neutral',
  dot = true,
  children,
  className,
}: {
  tone?: PillTone
  dot?: boolean
  children: ReactNode
  className?: string
}) {
  return (
    <span className={`tb-pill is-${tone}${className ? ` ${className}` : ''}`}>
      {dot && <i className="tb-pill-dot" aria-hidden />}
      <span>{children}</span>
    </span>
  )
}

export function ActiveStatusPill({ active, children }: {
  active: boolean
  children: ReactNode
}) {
  return <StatusPill tone={active ? 'passed' : 'neutral'}>{children}</StatusPill>
}

export function CodeChip({
  children,
  className,
  title,
}: {
  children: ReactNode
  className?: string
  title?: string
}) {
  return (
    <span className={`tb-rev-chip${className ? ` ${className}` : ''}`} title={title}>
      {children}
    </span>
  )
}
