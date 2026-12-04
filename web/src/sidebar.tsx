import type { ReactNode } from 'react'
import { Tooltip } from 'antd'
import {
  BranchesOutlined, CloseOutlined, DatabaseOutlined, ExperimentOutlined, FolderOpenOutlined, HistoryOutlined, HomeOutlined, KeyOutlined, TeamOutlined,
} from '@ant-design/icons'

export type NavItem = {
  readonly key: PageKey
  readonly label: string
  readonly icon: ReactNode
  readonly hidden?: boolean
}

export type NavGroup = {
  readonly id: 'workspace' | 'memory' | 'platform'
  readonly label: string
  readonly items: readonly NavItem[]
}

export const pages = [
  { key: '/home', label: '工作台概览', icon: <HomeOutlined /> },
  { key: '/approvals', label: '审批流程', icon: <BranchesOutlined />, hidden: true },
  { key: '/testbot', label: '测试中心', icon: <ExperimentOutlined /> },
  { key: '/project-memory', label: '文件浏览', icon: <FolderOpenOutlined /> },
  { key: '/environments', label: '环境管理', icon: <DatabaseOutlined /> },
  { key: '/users', label: '用户管理', icon: <TeamOutlined />, hidden: true },
  { key: '/mcp/manage', label: 'MCP服务', icon: <KeyOutlined /> },
  { key: '/traces', label: '跟踪记录', icon: <HistoryOutlined /> },
] as const

export type PageKey = typeof pages[number]['key']

export const navGroups: readonly NavGroup[] = [
  { id: 'workspace', label: '工作空间', items: pages.slice(0, 3) },
  { id: 'memory', label: '项目调研', items: [pages[3]] },
  { id: 'platform', label: '平台设置', items: pages.slice(4) },
]

export function getPageMeta(page: PageKey) {
  for (const group of navGroups) {
    const item = group.items.find(entry => entry.key === page)
    if (item) return { group, item }
  }
  return { group: navGroups[0], item: navGroups[0].items[0] }
}

export function BrandMark({ size = 28 }: { size?: number }) {
  return (
    <span className="sb-brand-mark" style={{ width: size, height: size, flexBasis: size }} aria-hidden="true">
      <svg viewBox="0 0 32 32" width={Math.round(size * 0.72)} height={Math.round(size * 0.72)} fill="none">
        <path
          d="M16 14v3.5m0 0H10.5a1 1 0 0 0-1 1V20m6.5-2.5h5.5a1 1 0 0 1 1 1V20"
          stroke="currentColor"
          strokeWidth="2.1"
          strokeLinecap="round"
          strokeLinejoin="round"
          opacity="0.88"
        />
        <rect x="11.5" y="5.5" width="9" height="8.5" rx="2.4" stroke="currentColor" strokeWidth="2.1" />
        <rect x="5" y="19.5" width="8.5" height="7" rx="2.2" stroke="currentColor" strokeWidth="2.1" />
        <rect x="18.5" y="19.5" width="8.5" height="7" rx="2.2" stroke="currentColor" strokeWidth="2.1" />
      </svg>
    </span>
  )
}

export function SidebarToggleIcon({ collapsed }: { collapsed: boolean }) {
  return (
    <svg viewBox="0 0 16 16" width="16" height="16" fill="none" aria-hidden="true">
      <rect x="1.75" y="2.25" width="12.5" height="11.5" rx="2.25" stroke="currentColor" strokeWidth="1.35" />
      <path d="M5.75 2.5v11" stroke="currentColor" strokeWidth="1.35" />
      {collapsed ? (
        <path d="M8.5 6.25L10.5 8l-2 1.75" stroke="currentColor" strokeWidth="1.35" strokeLinecap="round" strokeLinejoin="round" />
      ) : (
        <path d="M10.5 6.25L8.5 8l2 1.75" stroke="currentColor" strokeWidth="1.35" strokeLinecap="round" strokeLinejoin="round" />
      )}
    </svg>
  )
}

export function AppSidebar({
  page,
  collapsed,
  serviceHealthy,
  environmentCount,
  canManageUsers,
  onNavigate,
  onToggleCollapse,
  onCloseMobile,
  variant = 'desktop',
}: {
  page: PageKey
  collapsed: boolean
  serviceHealthy?: boolean
  environmentCount: number
  canManageUsers?: boolean
  onNavigate: (page: PageKey) => void
  onToggleCollapse?: () => void
  onCloseMobile?: () => void
  variant?: 'desktop' | 'mobile'
}) {
  const isRail = variant === 'desktop' && collapsed

  const statusTone = serviceHealthy === undefined ? 'checking' : serviceHealthy ? 'healthy' : 'unhealthy'
  const statusLabel = serviceHealthy === undefined ? '正在检查服务' : serviceHealthy ? '服务在线' : '服务连接异常'
  const statusTooltip = `${statusLabel} · ${environmentCount} 个已授权环境`

  const brandButton = (
    <button
      type="button"
      className="sb-brand"
      onClick={() => onNavigate('/home')}
      aria-label="返回工作台首页"
    >
      <BrandMark size={28} />
      {!isRail && <span className="sb-brand-name">DyBot</span>}
    </button>
  )

  return (
    <div className={`sb-shell${isRail ? ' is-rail' : ''}${variant === 'mobile' ? ' is-mobile' : ''}`}>
      <div className="sb-header">
        {isRail ? (
          <Tooltip title="dybot · 工作台概览" placement="right" mouseEnterDelay={0.12}>
            {brandButton}
          </Tooltip>
        ) : (
          brandButton
        )}

        {variant === 'desktop' && !isRail && onToggleCollapse && (
          <Tooltip title="收起侧边栏" placement="right" mouseEnterDelay={0.2}>
            <button
              type="button"
              className="sb-icon-btn"
              onClick={onToggleCollapse}
              aria-label="收起导航"
            >
              <SidebarToggleIcon collapsed={false} />
            </button>
          </Tooltip>
        )}

        {variant === 'mobile' && onCloseMobile && (
          <button
            type="button"
            className="sb-icon-btn"
            onClick={onCloseMobile}
            aria-label="关闭导航"
          >
            <CloseOutlined />
          </button>
        )}
      </div>

      <nav className="sb-nav" aria-label="主导航">
        {navGroups.map((group, groupIndex) => {
          const visibleItems = group.items.filter(item => !item.hidden || (item.key === '/users' && canManageUsers))
          return (
            <section className="sb-group" key={group.id} aria-label={group.label}>
              {isRail ? (
                groupIndex > 0 && <div className="sb-rail-divider" aria-hidden="true" />
              ) : (
                <div className="sb-group-head">
                  <span>{group.label}</span>
                </div>
              )}

              <div className="sb-group-items">
                  {visibleItems.map(item => {
                    const active = item.key === page
                    const badge = item.key === '/environments' && environmentCount > 0 ? environmentCount : undefined
                    const button = (
                      <button
                        type="button"
                        key={item.key}
                        className={`sb-item${active ? ' is-active' : ''}`}
                        aria-current={active ? 'page' : undefined}
                        aria-label={isRail ? item.label : undefined}
                        onClick={() => onNavigate(item.key)}
                      >
                        <span className="sb-item-icon" aria-hidden="true">{item.icon}</span>
                        {!isRail && <span className="sb-item-label">{item.label}</span>}
                        {!isRail && badge !== undefined && <span className="sb-item-badge">{badge}</span>}
                      </button>
                    )

                    return isRail ? (
                      <Tooltip key={item.key} title={badge !== undefined ? `${item.label} (${badge})` : item.label} placement="right" mouseEnterDelay={0.08}>
                        {button}
                      </Tooltip>
                    ) : (
                      button
                    )
                  })}
              </div>
            </section>
          )
        })}
      </nav>

      <div className="sb-footer">
        {isRail ? (
          <Tooltip title={statusTooltip} placement="right" mouseEnterDelay={0.08}>
            <button
              type="button"
              className={`sb-status-rail is-${statusTone}`}
              onClick={() => onNavigate('/environments')}
              aria-label={statusTooltip}
            >
              <span className={`status-dot is-${statusTone}`} />
            </button>
          </Tooltip>
        ) : (
          <div className={`sb-status-bar is-${statusTone}`} role="status">
            <span className={`status-dot is-${statusTone}`} aria-hidden="true" />
            <span className="sb-status-text">{statusLabel}</span>
          </div>
        )}
      </div>
    </div>
  )
}
