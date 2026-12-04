import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Alert, App, Avatar, Button, Card, ConfigProvider, Drawer, Form, Input, Layout,
  Skeleton, Spin, Statistic, Tooltip, Typography,
} from 'antd'
import {
  ApartmentOutlined, ApiOutlined, CheckCircleOutlined, DatabaseOutlined,
  ExperimentOutlined, LogoutOutlined, SafetyCertificateOutlined,
} from '@ant-design/icons'
import zhCN from 'antd/locale/zh_CN'
import 'antd/dist/reset.css'
import { request, type Environment, type Run, type Session } from './client'
import { EnvironmentsManagement } from './envs-management'
import { UsersManagement } from './users-management'
import { requestWorkbenchNavigation } from './navigation'
import { AppSidebar, BrandMark, getPageMeta, pages, SidebarToggleIcon, type PageKey } from './sidebar'
import { StatusPill } from './workbench-ui'
import { PageLoading, SimpleEmpty } from './platform-ui'
import './bot-workbench.css'
import './workbench.css'
import './testbot.css'

const Approvals = lazy(() => import('./wkf').then(module => ({ default: module.Approvals })))
const Testbot = lazy(() => import('./testbot').then(module => ({ default: module.Testbot })))
const McpCatalog = lazy(() => import('./mcp-catalog').then(module => ({ default: module.McpCatalog })))
const TraceRecords = lazy(() => import('./traces').then(module => ({ default: module.TraceRecords })))
const ProjectMemory = lazy(() => import('./project-memory'))

type BatchSummary = {
  id: string
  created_at: number
  submitted_by: string
  conclusion: 'passed' | 'pending' | 'reconciling' | 'not_passed' | 'cancelled'
  counts: { runs: number; passed: number; failed: number; unverified: number; pending: number; reconciling: number }
}

const SIDEBAR_COLLAPSED_KEY = 'dybot:sidebar-collapsed'

function readInitialCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function getInitialPage(): PageKey {
  const raw = window.location.pathname
  const path = raw.length > 1 ? raw.replace(/\/+$/, '') : raw
  if (path === '/' || !pages.some(page => page.key === path)) return '/home'
  return path as PageKey
}

function getGreeting(): string {
  const hour = new Date().getHours()
  if (hour < 6) return '夜深了'
  if (hour < 12) return '早上好'
  if (hour < 14) return '中午好'
  if (hour < 18) return '下午好'
  return '晚上好'
}

function logoutFromWorkbench(logout: () => void) {
  if (!requestWorkbenchNavigation()) return
  logout()
}

function Overview({ environments, onNavigate, session }: {
  environments: Environment[]; onNavigate: (page: PageKey, batchId?: string) => void; session: Session
}) {
  const [batches, setBatches] = useState<BatchSummary[]>()
  const [error, setError] = useState<string>()

  useEffect(() => {
    const controller = new AbortController()
    request<BatchSummary[]>('/test-batches?limit=8', { signal: controller.signal })
      .then(rows => { if (!controller.signal.aborted) setBatches(rows) })
      .catch((reason: Error) => { if (!controller.signal.aborted) setError(reason.message) })
    return () => controller.abort()
  }, [])

  const completed = batches?.filter(batch => !['pending', 'reconciling'].includes(batch.conclusion)) ?? []
  const passing = completed.filter(batch => batch.conclusion === 'passed').length
  const passRate = completed.length ? Math.round(passing / completed.length * 100) : undefined

  return <div className="overview-page">
    <section className="overview-welcome">
      <div>
        <Typography.Text className="eyebrow">DYBOT · ODOO 12 OPERATIONS</Typography.Text>
        <Typography.Title level={2}>{getGreeting()}，{session.username}</Typography.Title>
        <Typography.Paragraph>从这里管理业务测试与运行环境。</Typography.Paragraph>
      </div>
      <div className="welcome-art" aria-hidden="true"><span /><span /><span /><span /></div>
    </section>

    <div className="overview-section-heading">
      <div><Typography.Title level={4}>运行概况</Typography.Title><Typography.Text type="secondary">近期业务测试批次</Typography.Text></div>
      <Button type="link" onClick={() => onNavigate('/testbot')}>打开测试中心 <span aria-hidden>→</span></Button>
    </div>

    {error && <Alert type="warning" showIcon message="近期批次暂时无法读取" description={error} style={{ marginBottom: 16 }} />}
    <div className="overview-metrics">
      <Card className="metric-card"><Statistic title="已授权环境" value={environments.length} suffix="个" prefix={<DatabaseOutlined />} /></Card>
      <Card className="metric-card"><Statistic title="近期测试批次" value={batches?.length ?? 0} suffix="批" prefix={<ExperimentOutlined />} /></Card>
      <Card className="metric-card"><Statistic title="批次通过率" value={passRate ?? '—'} suffix={passRate === undefined ? '' : '%'} prefix={<CheckCircleOutlined />} /></Card>
    </div>

    <div className="overview-content-grid">
      <Card className="overview-card" title="最近的测试批次" extra={<Button type="link" onClick={() => onNavigate('/testbot')}>查看全部</Button>}>
        {batches === undefined ? <Skeleton active paragraph={{ rows: 4 }} /> : batches.length === 0
          ? <SimpleEmpty description="还没有测试批次" />
          : <div className="recent-batches">{batches.slice(0, 6).map(batch => <button className="recent-batch" key={batch.id} onClick={() => onNavigate('/testbot', batch.id)}>
            <span className="recent-batch-icon"><ExperimentOutlined /></span>
            <span className="recent-batch-copy"><strong>测试批次</strong><small>{new Date(batch.created_at * 1000).toLocaleString('zh-CN')} · {batch.submitted_by}</small></span>
            <StatusPill tone={batch.conclusion === 'passed' ? 'passed' : batch.conclusion === 'pending' ? 'running' : batch.conclusion === 'reconciling' ? 'warn' : batch.conclusion === 'cancelled' ? 'neutral' : 'failed'}>
              {({ passed: '全部通过', pending: '执行中', reconciling: '待核对', not_passed: '未全部通过', cancelled: '已取消' })[batch.conclusion]}
            </StatusPill>
          </button>)}</div>}
      </Card>

      <Card className="overview-card quick-actions-card" title="快捷入口">
        <button className="quick-action" onClick={() => onNavigate('/testbot')}><span className="quick-action-icon green"><SafetyCertificateOutlined /></span><span><strong>测试中心</strong><small>管理用例、工作流和运行记录</small></span><span className="quick-arrow">→</span></button>
        <button className="quick-action" onClick={() => onNavigate('/environments')}><span className="quick-action-icon blue"><DatabaseOutlined /></span><span><strong>环境管理</strong><small>管理 Odoo 连接、访问授权与连通性检查</small></span><span className="quick-arrow">→</span></button>
        <button className="quick-action" onClick={() => onNavigate('/mcp/manage')}><span className="quick-action-icon purple"><ApiOutlined /></span><span><strong>MCP服务</strong><small>查看已注册 MCP 服务、工具清单与接入配置</small></span><span className="quick-arrow">→</span></button>
      </Card>
    </div>
  </div>
}

function EnvironmentsPage({ session, environments, onChanged, run, setRun }: {
  session: Session; environments: Environment[]; onChanged: () => void
  run?: Run; setRun: (run?: Run) => void
}) {
  const [starting, setStarting] = useState(false)
  const { message } = App.useApp()
  const active = run?.status === 'queued' || run?.status === 'running'
  async function startCheck(environmentId: string) {
    setStarting(true)
    try {
      setRun(await request<Run>('/environments/' + encodeURIComponent(environmentId) + '/check', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify({ request_id: crypto.randomUUID() }),
      }))
    } catch (reason) { void message.error((reason as Error).message) }
    finally { setStarting(false) }
  }

  return (
    <EnvironmentsManagement
      session={session}
      environments={environments}
      onChanged={onChanged}
      checking={active || starting}
      onCheck={startCheck}
      run={run}
      onDismissRun={() => setRun(undefined)}
    />
  )
}

function Workbench({ session, logout }: { session: Session; logout: () => void }) {
  const [environments, setEnvironments] = useState<Environment[]>([])
  const [checkRun, setCheckRun] = useState<Run>()
  const [page, setPage] = useState<PageKey>(getInitialPage)
  const [collapsed, setCollapsed] = useState<boolean>(readInitialCollapsed)
  const [mobileOpen, setMobileOpen] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string>()
  const [environmentVersion, setEnvironmentVersion] = useState(0)
  const [serviceHealthy, setServiceHealthy] = useState<boolean>()
  const { group: currentGroup, item: current } = getPageMeta(page)
  const pageNeedsEnvironments = ['/home', '/approvals', '/testbot', '/environments', '/traces'].includes(page)
  const previousLocation = useRef(window.location.pathname + window.location.search)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    request<Environment[]>('/environments', { signal: controller.signal })
      .then(rows => { if (!controller.signal.aborted) { setEnvironments(rows); setError(undefined) } })
      .catch((reason: Error) => { if (!controller.signal.aborted) setError(reason.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    request<{ status: string }>('/health', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setServiceHealthy(result.status === 'ok') })
      .catch(() => { if (!controller.signal.aborted) setServiceHealthy(false) })
    return () => controller.abort()
  }, [environmentVersion])

  const checkRunId = checkRun?.id
  const checking = checkRun?.status === 'queued' || checkRun?.status === 'running'
  useEffect(() => {
    if (!checkRunId || !checking) return
    const controller = new AbortController()
    const refresh = async () => {
      try {
        const next = await request<Run>('/runs/' + encodeURIComponent(checkRunId), { signal: controller.signal })
        if (!controller.signal.aborted) setCheckRun(next)
      } catch { /* Keep polling through transient network errors. */ }
    }
    void refresh()
    const interval = window.setInterval(() => { void refresh() }, 3000)
    return () => { controller.abort(); window.clearInterval(interval) }
  }, [checkRunId, checking])

  useEffect(() => {
    const onPopState = () => {
      if (!requestWorkbenchNavigation()) {
        window.history.pushState(window.history.state, '', previousLocation.current)
        return
      }
      previousLocation.current = window.location.pathname + window.location.search
      setPage(getInitialPage())
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  useEffect(() => {
    const media = window.matchMedia('(max-width: 720px)')
    const onChange = () => { if (!media.matches) setMobileOpen(false) }
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])

  function toggleCollapsed() {
    setCollapsed(value => {
      const next = !value
      try { window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, next ? '1' : '0') } catch { /* ignore storage errors */ }
      return next
    })
  }

  function navigate(next: PageKey, batchId?: string) {
    if (!requestWorkbenchNavigation()) return
    const location = next + (batchId ? `?batch=${encodeURIComponent(batchId)}` : '')
    if (window.location.pathname + window.location.search !== location) window.history.pushState({}, '', location)
    previousLocation.current = location
    setPage(next)
  }

  function choosePage(next: PageKey) {
    navigate(next)
    setMobileOpen(false)
  }

  return <Layout className="app-layout">
    <Drawer rootClassName="mobile-nav-drawer" placement="left" width={268} open={mobileOpen}
      onClose={() => setMobileOpen(false)} title={null} closeIcon={null}>
      <AppSidebar
        variant="mobile"
        page={page}
        collapsed={false}
        serviceHealthy={serviceHealthy}
        environmentCount={environments.length}
        canManageUsers={Boolean(session.environment_admin)}
        onNavigate={choosePage}
        onCloseMobile={() => setMobileOpen(false)}
      />
    </Drawer>
    <aside className={`app-sider${collapsed ? ' is-collapsed' : ''}`} aria-label="主侧边栏">
      <AppSidebar
        variant="desktop"
        page={page}
        collapsed={collapsed}
        serviceHealthy={serviceHealthy}
        environmentCount={environments.length}
        canManageUsers={Boolean(session.environment_admin)}
        onNavigate={navigate}
        onToggleCollapse={toggleCollapsed}
      />
    </aside>
    <Layout className="app-main-layout">
      <Layout.Header className="app-topbar">
        <div className="topbar-leading">
          <button
            type="button"
            className="topbar-nav-btn mobile-menu-trigger"
            aria-label="打开导航"
            onClick={() => setMobileOpen(true)}
          >
            <SidebarToggleIcon collapsed={true} />
          </button>
          {collapsed && (
            <>
              <Tooltip title="展开侧边栏" placement="bottom" mouseEnterDelay={0.18}>
                <button
                  type="button"
                  className="topbar-nav-btn desktop-expand-trigger"
                  aria-label="展开导航"
                  onClick={toggleCollapsed}
                >
                  <SidebarToggleIcon collapsed={true} />
                </button>
              </Tooltip>
              <span className="topbar-divider desktop-expand-trigger" aria-hidden="true" />
            </>
          )}
          <div className="topbar-context">
            <span className="topbar-section">{currentGroup.label}</span>
            <span className="topbar-separator">/</span>
            <strong>{current.label}</strong>
          </div>
        </div>
        <div className="topbar-account">
          <div className="account-chip">
            <Avatar size={26}>{session.username.slice(0, 1).toUpperCase()}</Avatar>
            <span className="account-name">{session.username}</span>
          </div>
          <Button className="topbar-logout" type="text" aria-label="退出" icon={<LogoutOutlined />} onClick={() => logoutFromWorkbench(logout)}>退出</Button>
        </div>
      </Layout.Header>
      <Layout.Content className={['/testbot', '/mcp/manage', '/environments', '/traces', '/project-memory'].includes(page) ? 'app-content app-content-flush' : 'app-content'}>
        {error && pageNeedsEnvironments && <Alert showIcon type="error" message="环境列表加载失败" description={error} action={<Button onClick={() => setEnvironmentVersion(value => value + 1)}>重试</Button>} style={{ marginBottom: 20 }} />}
        {loading && pageNeedsEnvironments ? <PageLoading />
          : page === '/home' ? <Overview environments={environments} onNavigate={navigate} session={session} />
            : page === '/approvals' ? <Suspense fallback={<PageLoading />}><Approvals session={session} environments={environments} /></Suspense>
              : page === '/testbot' ? <Suspense fallback={<PageLoading />}><Testbot session={session} environments={environments} request={request} /></Suspense>
                : page === '/mcp/manage' ? <Suspense fallback={<PageLoading />}><McpCatalog /></Suspense>
                  : page === '/traces' ? <Suspense fallback={<PageLoading />}><TraceRecords environments={environments} session={session} /></Suspense>
                  : page === '/project-memory' ? <Suspense fallback={<PageLoading />}><ProjectMemory /></Suspense>
                    : page === '/users' && session.environment_admin ? <UsersManagement session={session} />
                    : <EnvironmentsPage session={session} environments={environments} onChanged={() => setEnvironmentVersion(value => value + 1)} run={checkRun} setRun={setCheckRun} />}
      </Layout.Content>
    </Layout>
  </Layout>
}

const botPages = {
  wkf: { title: '审批流程' },
  testbot: { title: '测试中心' },
}
type Bot = keyof typeof botPages

function BotWorkbench({ session, logout }: { session: Session; logout: () => void }) {
  const [environments, setEnvironments] = useState<Environment[]>()
  const [error, setError] = useState<string>()
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    request<Environment[]>('/environments', { signal: controller.signal })
      .then(rows => { if (!controller.signal.aborted) setEnvironments(rows) })
      .catch((reason: Error) => { if (!controller.signal.aborted) setError(reason.message) })
    return () => controller.abort()
  }, [attempt])
  return <div className="bot-workbench">
    <header className="bot-header"><Typography.Title level={1}><ApartmentOutlined /> {botPages.wkf.title}</Typography.Title>
      <nav className="bot-nav" aria-label="切换工作台">{(Object.keys(botPages) as Bot[]).map(name => <a key={name} href={'/' + name} aria-current={name === 'wkf' ? 'page' : undefined}>{botPages[name].title}</a>)}</nav>
      <div className="bot-account"><Typography.Text ellipsis title={session.username}>{session.username}</Typography.Text><Button type="text" onClick={() => logoutFromWorkbench(logout)}>退出</Button></div>
    </header>
    <main className="bot-main">{error ? <Alert type="error" showIcon message={error} action={<Button onClick={() => { setError(undefined); setAttempt(value => value + 1) }}>重试</Button>} />
      : environments ? <Suspense fallback={<Spin />}><Approvals session={session} environments={environments} /></Suspense> : <Spin />}</main>
  </div>
}

const isStandaloneWkf = /^\/wkf\/?$/.test(window.location.pathname)
document.title = isStandaloneWkf ? botPages.wkf.title : 'dybot'

function Dybot() {
  const [session, setSession] = useState<Session | null>()
  const [error, setError] = useState<string>()
  const [loading, setLoading] = useState(false)
  const { message } = App.useApp()
  useEffect(() => { request<Session>('/session').then(setSession).catch(() => setSession(null)) }, [])
  if (session === undefined) return <Spin fullscreen />
  if (session) {
    const logout = async () => {
      try {
        await request('/session', { method: 'DELETE', headers: { 'X-CSRF-Token': session.csrf_token } })
        setSession(null)
      } catch (reason) { void message.error((reason as Error).message) }
    }
    return isStandaloneWkf ? <BotWorkbench session={session} logout={logout} /> : <Workbench session={session} logout={logout} />
  }
  return <main className="login-screen"><div className="login-decoration"><span /><span /><span /></div><Card className="login-card">
    <div className="login-brand"><BrandMark size={38} /><span>dybot<small>ODOO OPERATIONS</small></span></div>
    <Typography.Title level={3}>欢迎回来</Typography.Title><Typography.Paragraph type="secondary">登录工作台以继续管理业务流程。</Typography.Paragraph>
    {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 20 }} />}
    <Form layout="vertical" requiredMark={false} onFinish={async (values: { username: string; password: string }) => {
      setLoading(true); setError(undefined)
      try { setSession(await request<Session>('/session', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(values) })) }
      catch (reason) { setError((reason as Error).message) }
      finally { setLoading(false) }
    }}>
      <Form.Item name="username" label="用户名" rules={[{ required: true, message: '请输入用户名' }]}><Input autoComplete="username" size="large" /></Form.Item>
      <Form.Item name="password" label="密码" rules={[{ required: true, message: '请输入密码' }]}><Input.Password autoComplete="current-password" size="large" /></Form.Item>
      <Button type="primary" htmlType="submit" loading={loading} size="large" block>登录工作台</Button>
    </Form>
  </Card></main>
}

createRoot(document.getElementById('root')!).render(
  <ConfigProvider locale={zhCN} theme={{ token: {
    colorPrimary: '#147a72', colorLink: '#147a72', colorSuccess: '#23856d', colorWarning: '#c48432', colorError: '#c55252',
    colorText: '#243248', colorTextSecondary: '#748096', colorBgLayout: '#f4f6fa', borderRadius: 10,
    fontFamily: 'var(--ui-font)', fontSize: 13, controlHeight: 38,
  }, components: { Card: { headerFontSize: 15 }, Button: { fontWeight: 550 } } }}>
    <App><Dybot /></App>
  </ConfigProvider>,
)
