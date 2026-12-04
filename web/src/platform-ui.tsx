import type { ComponentProps, ReactNode } from 'react'
import { Empty, Spin, Table, type TableProps } from 'antd'
import './scroll-table.css'

export function PageLoading() {
  return <div className="page-loading"><Spin size="large" /></div>
}

export function TableCellStack({ children }: { children: ReactNode }) {
  return <div className="tb-cell-stack">{children}</div>
}

export function StatItem({ children }: { children: ReactNode }) {
  return <div className="tb-stat-item">{children}</div>
}

export function OperationsStrip({ className, children }: {
  className?: string
  children: ReactNode
}) {
  return <div className={`tb-ops-strip${className ? ` ${className}` : ''}`}>{children}</div>
}

export function WorkbenchPanelHeader({ children }: { children: ReactNode }) {
  return <div className="tb-panel-head">{children}</div>
}

export function SimpleEmpty(props: ComponentProps<typeof Empty>) {
  return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} {...props} />
}

export function PlatformHeader({ title, icon, filters, actions }: {
  title: string
  icon: ReactNode
  filters?: ReactNode
  actions: ReactNode
}) {
  return (
    <header className="tb-module-header platform-header">
      <h1 className="tb-brand">
        <span className="tb-brand-mark" aria-hidden="true">{icon}</span>
        <span>{title}</span>
      </h1>
      {filters}
      <div className="tb-header-actions">{actions}</div>
    </header>
  )
}

export function PlatformFilters<Value extends string>({ label, value, options, onChange }: {
  label: string
  value: Value
  options: readonly (readonly [Value, string, number])[]
  onChange: (value: Value) => void
}) {
  return (
    <nav className="tb-side-nav" aria-label={label}>
      {options.map(([key, name, count]) => (
        <button
          key={key}
          type="button"
          className={value === key ? 'is-active' : ''}
          aria-pressed={value === key}
          onClick={() => onChange(key)}
        >
          <span>{name}</span>
          <span className="tb-nav-count">{count}</span>
        </button>
      ))}
    </nav>
  )
}

export function ScrollTable<Row extends object>({ rootClassName, scroll, ...props }: TableProps<Row>) {
  return (
    <Table<Row>
      {...props}
      rootClassName={rootClassName ? `scroll-table ${rootClassName}` : 'scroll-table'}
      scroll={{ ...scroll, x: scroll?.x ?? true }}
    />
  )
}

export function PlatformTable<Row extends object>({ panelTitle, ...props }: Omit<TableProps<Row>, 'className' | 'size'> & {
  panelTitle?: string
}) {
  return (
    <div className={panelTitle ? 'tb-panel' : 'tb-panel platform-table-panel'}>
      {panelTitle && <div className="tb-panel-head">
        <span className="tb-panel-title">{panelTitle}</span>
      </div>}
      <ScrollTable<Row> {...props} className="tb-table-flush" size="small" />
    </div>
  )
}
