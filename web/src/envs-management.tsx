import { useEffect, useMemo, useState } from 'react'
import {
  Alert, App, Button, Checkbox, Col, Collapse, Dropdown, Empty, Form, Input, Modal, Popconfirm,
  Row, Space, Table, Typography,
} from 'antd'
import {
  ApiOutlined, CheckCircleOutlined, CloseOutlined, CloudServerOutlined,
  DatabaseOutlined, EllipsisOutlined, GlobalOutlined, InfoCircleOutlined, KeyOutlined,
  LockOutlined, PlusOutlined, ReloadOutlined, SafetyCertificateOutlined, SearchOutlined,
  SettingOutlined, TagOutlined, UserOutlined,
} from '@ant-design/icons'
import type { Environment, Run, Session } from './client'
import { RequestError, request } from './client'
import { TestbotAdminDrawer } from './testbot/admin-ops'
import { CodeChip, StatusPill, type PillTone } from './workbench-ui'

type EnvironmentRecord = Environment & {
  url: string; database: string; login: string; password_configured: boolean; active: boolean
}
type EnvironmentFields = Omit<EnvironmentRecord, 'active'> & {
  password?: string
  grant_self?: boolean
  bind_mcp_check?: boolean
  physical_database?: string
}
type ProbeResult = { ok: boolean; code: string; uid: number | null; password_configured: boolean; latency_ms: number }
type StatusFilter = 'all' | 'active' | 'inactive'

function probeMessage(code: string) {
  const messages: Record<string, string> = {
    invalid_endpoint: '地址格式无效。请使用 HTTPS，内网环境可使用私有 IP 的 HTTP 地址。',
    missing_credentials: '环境登录密码未配置，请在环境设置中保存密码。',
    authentication_failed: '登录失败。请核对数据库名、登录名和 Runner 密码。',
    connection_failed: '无法连接服务。请检查地址、端口和网络访问。',
    odoo_rpc_failed: 'Odoo 接口响应异常，请确认服务可用。',
    unexpected_user_record: '登录成功，但无法读取当前用户信息。请检查 Odoo 权限。',
  }
  return messages[code] ?? '连接检查未通过，请核对环境配置和服务日志。'
}

function runStatusMeta(status: string): { label: string; tone: PillTone; stripClass: string } {
  if (status === 'succeeded') return { label: '连接正常', tone: 'passed', stripClass: 'is-passed' }
  if (status === 'failed') return { label: '连接失败', tone: 'failed', stripClass: 'is-failed' }
  if (status === 'queued') return { label: '排队中', tone: 'running', stripClass: 'is-info' }
  if (status === 'running') return { label: '检查中', tone: 'running', stripClass: 'is-info' }
  if (status === 'not_executed') return { label: '未执行', tone: 'neutral', stripClass: 'is-info' }
  return { label: status, tone: 'neutral', stripClass: 'is-info' }
}

type EnvironmentToken = { id: string; expires_at: number }

function TokenList({ session, environmentId }: { session: Session; environmentId: string }) {
  const { message } = App.useApp()
  const [rows, setRows] = useState<EnvironmentToken[]>()
  const [token, setToken] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [loadError, setLoadError] = useState<string>()
  const path = '/environments/' + encodeURIComponent(environmentId) + '/mcp-tokens'
  const headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token }

  async function refreshRows() {
    setLoadError(undefined)
    try {
      setRows(await request<EnvironmentToken[]>(path))
    } catch (error) {
      setLoadError((error as Error).message)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    request<EnvironmentToken[]>(path, { signal: controller.signal })
      .then(tokens => { if (!controller.signal.aborted) { setRows(tokens); setLoadError(undefined) } })
      .catch((error: Error) => { if (!controller.signal.aborted) setLoadError(error.message) })
    return () => controller.abort()
  }, [path])

  async function issue() {
    setBusy(true)
    setToken(undefined)
    try {
      const issued = await request<{ token: string }>(path, { method: 'POST', headers })
      setToken(issued.token)
      void message.success('授权码已签发，请立即复制保存')
      await refreshRows()
    } catch (error) { void message.error((error as Error).message) }
    finally { setBusy(false) }
  }

  async function revoke(id: string) {
    setBusy(true)
    try {
      await request(path + '/' + encodeURIComponent(id), { method: 'DELETE', headers })
      setToken(undefined)
      setRows(current => current?.filter(row => row.id !== id))
      void message.success('授权码已撤销')
    } catch (error) { void message.error((error as Error).message) }
    finally { setBusy(false) }
  }

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Space style={{ width: '100%', justifyContent: 'space-between' }} wrap>
        <Typography.Text type="secondary">{rows?.length ?? 0} 个有效授权码</Typography.Text>
        <Button size="small" type="primary" icon={<PlusOutlined />} loading={busy}
          disabled={!rows && !loadError} onClick={() => void issue()}>
          签发授权码
        </Button>
      </Space>
      {token && (
        <Alert
          type="info"
          showIcon
          message="请立即保存授权码，明文仅在签发后显示一次。"
          description={(
            <Space direction="vertical" size={6} style={{ width: '100%' }}>
              <Typography.Text className="tb-endpoint-code" code copyable>{token}</Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
                接入地址：<code className="tb-mono">{window.location.origin}/mcp</code>（Header: <code className="tb-mono">Authorization: Bearer &lt;授权码&gt;</code>）
              </Typography.Text>
            </Space>
          )}
        />
      )}
      {loadError && (
        <Alert
          type="error"
          showIcon
          message="授权码列表加载失败"
          description={loadError}
          action={<Button size="small" disabled={busy} onClick={() => void refreshRows()}>重试</Button>}
        />
      )}
      <Table<EnvironmentToken>
        className="environment-token-table"
        rowKey="id"
        loading={!rows && !loadError}
        dataSource={rows ?? []}
        size="small"
        pagination={false}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无有效授权码" /> }}
        columns={[
          {
            title: '授权码指纹',
            dataIndex: 'id',
            render: (id: string) => <CodeChip>{id.slice(0, 12)}</CodeChip>,
          },
          {
            title: '到期时间',
            dataIndex: 'expires_at',
            render: (value: number) => <span className="tb-cell-secondary">{new Date(value * 1000).toLocaleString('zh-CN')}</span>,
          },
          {
            title: '操作',
            key: 'actions',
            align: 'right',
            width: 80,
            render: (_, row) => (
              <Popconfirm title="撤销此授权码？" okText="撤销" cancelText="取消" onConfirm={() => revoke(row.id)}>
                <Button size="small" type="link" danger disabled={busy}>撤销</Button>
              </Popconfirm>
            ),
          },
        ]}
      />
    </Space>
  )
}

export function EnvironmentsManagement({
  session, environments, onChanged, checking, onCheck, run, onDismissRun,
}: {
  session: Session
  environments: Environment[]
  onChanged: () => void
  checking: boolean
  onCheck: (environmentId: string) => void
  run?: Run
  onDismissRun?: () => void
}) {
  const { message, modal } = App.useApp()
  const [rows, setRows] = useState<EnvironmentRecord[]>()
  const [denied, setDenied] = useState(false)
  const [error, setError] = useState<string>()
  const [refreshing, setRefreshing] = useState(false)
  const [mutating, setMutating] = useState(false)
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<EnvironmentRecord>()
  const [opsEnv, setOpsEnv] = useState<EnvironmentRecord>()
  const [tokenEnvId, setTokenEnvId] = useState<string>()
  const [probeResult, setProbeResult] = useState<ProbeResult>()
  const [probingId, setProbingId] = useState<string>()
  const [probingForm, setProbingForm] = useState(false)
  const [probeResults, setProbeResults] = useState<Record<string, ProbeResult>>({})
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [form] = Form.useForm<EnvironmentFields>()

  async function refresh() {
    setRefreshing(true)
    setError(undefined)
    try {
      setRows(await request<EnvironmentRecord[]>('/admin/environments'))
      setDenied(false)
    } catch (reason) {
      if (reason instanceof RequestError && reason.status === 403) setDenied(true)
      else setError((reason as Error).message)
    } finally {
      setRefreshing(false)
    }
  }

  useEffect(() => { void refresh() }, [])

  function openCreate() {
    setEditing(undefined)
    setProbeResult(undefined)
    setModalOpen(true)
  }

  function openEdit(row: EnvironmentRecord) {
    setEditing(row)
    setProbeResult(undefined)
    setModalOpen(true)
  }

  useEffect(() => {
    if (!modalOpen) return
    if (editing) form.setFieldsValue(editing)
    else {
      form.resetFields()
      form.setFieldsValue({
        grant_self: true,
        bind_mcp_check: false,
      })
    }
  }, [editing, form, modalOpen])

  async function probeForm() {
    try {
    const values = await form.validateFields(['url', 'database', 'login', 'password'])
      setProbingForm(true)
      setProbeResult(undefined)
      const result = editing && !values.password
        ? await request<ProbeResult>(`/admin/environments/${encodeURIComponent(editing.id)}/probe`, {
            method: 'POST', headers: { 'X-CSRF-Token': session.csrf_token },
          })
        : await request<ProbeResult>('/admin/environments/probe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
            body: JSON.stringify(values),
          })
      setProbeResult(result)
    } catch (reason) {
      if (!(reason instanceof Error && 'errorFields' in reason)) void message.error((reason as Error).message)
    } finally { setProbingForm(false) }
  }

  async function probeSaved(row: EnvironmentRecord) {
    setProbingId(row.id)
    try {
      const result = await request<ProbeResult>(`/admin/environments/${encodeURIComponent(row.id)}/probe`, {
        method: 'POST', headers: { 'X-CSRF-Token': session.csrf_token },
      })
      setProbeResults(current => ({ ...current, [row.id]: result }))
    } catch (reason) { void message.error((reason as Error).message) }
    finally { setProbingId(undefined) }
  }

  async function submit(values: EnvironmentFields) {
    setMutating(true)
    const trimmed = {
      name: values.name.trim(),
      url: values.url.trim(),
      database: values.database.trim(),
      login: values.login.trim(),
      ...(values.password ? { password: values.password } : {}),
    }
    const body = editing
      ? { ...trimmed, active: editing.active }
      : {
          ...trimmed,
          id: values.id.trim(),
          grant_self: Boolean(values.grant_self),
          bind_mcp_check: Boolean(values.bind_mcp_check),
          physical_database: values.physical_database?.trim() || null,
        }
    try {
      await request(editing
        ? `/admin/environments/${encodeURIComponent(editing.id)}`
        : '/admin/environments', {
        method: editing ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify(body),
      })
      setModalOpen(false)
      await refresh()
      onChanged()
      void message.success(editing ? '环境信息已更新' : '环境已新增')
    } catch (reason) { void message.error((reason as Error).message) }
    finally { setMutating(false) }
  }

  async function setActive(row: EnvironmentRecord, active: boolean) {
    setMutating(true)
    try {
      await request(`/admin/environments/${encodeURIComponent(row.id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify({
          name: row.name, url: row.url, database: row.database,
          login: row.login, active,
        }),
      })
      await refresh()
      onChanged()
    } catch (reason) { void message.error((reason as Error).message) }
    finally { setMutating(false) }
  }

  async function removeEnvironment(row: EnvironmentRecord) {
    setMutating(true)
    try {
      await request(`/admin/environments/${encodeURIComponent(row.id)}`, {
        method: 'DELETE',
        headers: { 'X-CSRF-Token': session.csrf_token },
      })
      setProbeResults(current => {
        if (!(row.id in current)) return current
        const next = { ...current }
        delete next[row.id]
        return next
      })
      if (run?.environment_id === row.id) onDismissRun?.()
      await refresh()
      onChanged()
      void message.success(`环境「${row.name}」已删除`)
    } catch (reason) { void message.error((reason as Error).message) }
    finally { setMutating(false) }
  }

  const isAdminMode = !(denied || (error && !rows))
  const stats = useMemo(() => {
    const all = rows ?? []
    const activeCount = all.filter(item => item.active).length
    const inactiveCount = all.length - activeCount
    return { total: all.length, activeCount, inactiveCount }
  }, [rows])

  const tokenEnv = environments.find(env => env.id === tokenEnvId)
  const environmentActions = (id: string) => (
    <>
      <Button size="small" icon={<ApiOutlined />} disabled={checking} onClick={() => onCheck(id)}>检查连接</Button>
      <Button size="small" icon={<KeyOutlined />} onClick={() => setTokenEnvId(id)}>MCP 授权码</Button>
    </>
  )
  const tokenDialog = tokenEnv && (
    <Modal
      className="environment-form-modal"
      open
      width={560}
      title={(
        <div className="env-modal-head">
          <span className="tb-brand-mark"><KeyOutlined /></span>
          <div className="env-modal-head-copy">
            <span className="env-modal-head-title">
              <span>MCP 授权码</span>
              <CodeChip>{tokenEnv.name}</CodeChip>
            </span>
            <span className="env-modal-head-sub">签发或撤销外部 AI 客户端访问该环境的 Bearer 授权码</span>
          </div>
        </div>
      )}
      footer={null}
      onCancel={() => setTokenEnvId(undefined)}
    >
      <TokenList key={tokenEnv.id} session={session} environmentId={tokenEnv.id} />
    </Modal>
  )

  const runMeta = run ? runStatusMeta(run.status) : undefined
  const runEnvName = run ? (environments.find(env => env.id === run.environment_id)?.name ?? run.environment_id) : undefined

  const runBanner = run && runMeta && (
    <div className={`tb-ops-strip ${runMeta.stripClass}`}>
      <div className="tb-ops-strip-left">
        <span className="tb-ops-dot" />
        <strong>最近连接检查 · {runEnvName}</strong>
        <StatusPill tone={runMeta.tone}>{runMeta.label}</StatusPill>
        <span className="tb-ops-metric">
          运行 ID
          <Typography.Text className="tb-endpoint-code" code copyable={{ text: run.id }}>
            {run.id.slice(0, 12)}
          </Typography.Text>
        </span>
        {run.result?.uid !== undefined && (
          <span className="tb-ops-metric">Odoo UID <strong>{run.result.uid}</strong></span>
        )}
        {run.result?.code && (
          <span className="tb-ops-metric">诊断码 <strong>{run.result.code}</strong></span>
        )}
      </div>
      {onDismissRun && (
        <Button size="small" type="text" icon={<CloseOutlined />} aria-label="关闭检查结果" onClick={onDismissRun} />
      )}
    </div>
  )

  const visibleRows = (rows ?? []).filter(row => {
    if (statusFilter === 'active' && !row.active) return false
    if (statusFilter === 'inactive' && row.active) return false
    const q = search.trim().toLowerCase()
    if (!q) return true
    return [row.id, row.name, row.url, row.database, row.login].some(value => value.toLowerCase().includes(q))
  })

  if (!isAdminMode) {
    return (
      <section className="tb-page management-page" aria-label="环境管理">
        <header className="tb-module-header">
          <h1 className="tb-brand">
            <span className="tb-brand-mark"><DatabaseOutlined /></span>
            <span>环境管理</span>
          </h1>
          <div className="tb-header-actions">
            <span className="tb-header-meta">{environments.length} 个已授权环境</span>
          </div>
        </header>
        {runBanner}
        {error && (
          <div className="tb-panel-body" style={{ paddingBottom: 0 }}>
            <Alert type="error" showIcon message={error} action={<Button size="small" onClick={() => void refresh()}>重试</Button>} />
          </div>
        )}
        <div className="tb-panel" style={{ borderBottom: 0 }}>
          <Table<Environment>
            className="tb-table-flush"
            rowKey="id"
            size="small"
            dataSource={environments}
            pagination={{ hideOnSinglePage: true }}
            locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前账号暂无已授权环境" /> }}
            columns={[
              {
                title: '环境',
                dataIndex: 'name',
                render: (name: string, row) => (
                  <div className="tb-cell-stack">
                    <span className="tb-cell-primary">{name}</span>
                    <CodeChip>{row.id}</CodeChip>
                  </div>
                ),
              },
              {
                title: '操作',
                align: 'right',
                render: (_, row) => <Space size={6} wrap>{environmentActions(row.id)}</Space>,
              },
            ]}
          />
        </div>
        {tokenDialog}
      </section>
    )
  }

  return (
    <section className="tb-page management-page" aria-label="环境管理">
      <header className="tb-module-header">
        <h1 className="tb-brand">
          <span className="tb-brand-mark"><DatabaseOutlined /></span>
          <span>环境管理</span>
        </h1>
        <nav className="tb-side-nav" aria-label="筛选环境状态">
          {([
            ['all', '全部环境', stats.total],
            ['active', '已启用', stats.activeCount],
            ['inactive', '已停用', stats.inactiveCount],
          ] as const).map(([key, label, count]) => (
            <button
              key={key}
              type="button"
              className={statusFilter === key ? 'is-active' : ''}
              aria-pressed={statusFilter === key}
              onClick={() => setStatusFilter(key)}
            >
              <span>{label}</span>
              <span className="tb-nav-count">{count}</span>
            </button>
          ))}
        </nav>
        <div className="tb-header-actions">
          <Input
            className="tb-header-search"
            size="small"
            prefix={<SearchOutlined />}
            allowClear
            value={search}
            onChange={event => setSearch(event.target.value)}
            aria-label="搜索环境"
            placeholder="搜索名称、ID、地址或数据库"
          />
          <Button size="small" icon={<ReloadOutlined />} onClick={() => void refresh()} loading={refreshing}
            aria-label="刷新环境列表">
            刷新
          </Button>
          <Button size="small" type="primary" icon={<PlusOutlined />} onClick={openCreate} disabled={mutating}>
            新增环境
          </Button>
        </div>
      </header>

      <div className="tb-stat-strip">
        <div className="tb-stat-item">
          <div className="tb-stat-copy">
            <span className="tb-stat-label"><DatabaseOutlined /> 纳管环境</span>
            <span className="tb-stat-sub">已启用 {stats.activeCount} · 已停用 {stats.inactiveCount}</span>
          </div>
          <span className="tb-stat-value">{stats.total}</span>
        </div>
        <div className="tb-stat-item">
          <div className="tb-stat-copy">
            <span className="tb-stat-label"><SafetyCertificateOutlined /> 当前已授权</span>
            <span className="tb-stat-sub">可执行连接检查与 MCP 授权</span>
          </div>
          <span className="tb-stat-value is-accent">{environments.length}</span>
        </div>
        <div className="tb-stat-item">
          <div className="tb-stat-copy">
            <span className="tb-stat-label"><CheckCircleOutlined /> 最近连接检查</span>
            <span className="tb-stat-sub">{runEnvName ? `目标：${runEnvName}` : '尚未发起连接检查'}</span>
          </div>
          {runMeta ? <StatusPill tone={runMeta.tone}>{runMeta.label}</StatusPill> : <span className="tb-stat-value is-muted">—</span>}
        </div>
      </div>

      {runBanner}

      <div className="environment-list-panel">
        {error && (
          <div className="tb-panel-body" style={{ paddingBottom: 0 }}>
            <Alert type="error" showIcon message={error} />
          </div>
        )}
        <div className="tb-panel" style={{ borderBottom: 0 }}>
          <Table<EnvironmentRecord>
            className="tb-table-flush"
            rowKey="id"
            loading={refreshing || mutating || !rows}
            dataSource={visibleRows}
            size="small"
            pagination={{ pageSize: 10, hideOnSinglePage: true, showSizeChanger: false }}
            locale={{
              emptyText: rows?.length
                ? (
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配当前筛选条件的环境">
                    <Button size="small" onClick={() => { setSearch(''); setStatusFilter('all') }}>重置筛选</Button>
                  </Empty>
                )
                : (
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有环境">
                    <Button size="small" type="primary" icon={<PlusOutlined />} onClick={openCreate}>新增环境</Button>
                  </Empty>
                ),
            }}
            columns={[
              {
                title: '环境',
                dataIndex: 'name',
                render: (name: string, row) => (
                  <div className="tb-cell-stack">
                    <span className="tb-cell-primary">{name}</span>
                    <CodeChip>{row.id}</CodeChip>
                  </div>
                ),
              },
              {
                title: 'HRP 地址 / 数据库',
                dataIndex: 'url',
                responsive: ['sm'],
                render: (url: string, row) => (
                  <div className="tb-cell-stack">
                    <Typography.Text ellipsis={{ tooltip: url }} style={{ maxWidth: 320, fontSize: 12.5, color: 'var(--tb-ink)' }}>
                      {url}
                    </Typography.Text>
                    <span className="tb-cell-secondary">{row.database}</span>
                  </div>
                ),
              },
              {
                title: '运行账号',
                dataIndex: 'login',
                responsive: ['md'],
                render: (login: string, row) => (
                  <div className="tb-cell-stack">
                    <span style={{ fontSize: 12.5, color: 'var(--tb-ink)' }}>{login}</span>
                    <CodeChip>{row.password_configured ? '已设置' : '未设置'}</CodeChip>
                  </div>
                ),
              },
              {
                title: '状态',
                dataIndex: 'active',
                width: 104,
                responsive: ['sm'],
                render: (active: boolean) => (
                  <StatusPill tone={active ? 'passed' : 'neutral'}>
                    {active ? '已启用' : '已停用'}
                  </StatusPill>
                ),
              },
              {
                title: '操作',
                key: 'actions',
                align: 'right',
                render: (_, row) => {
                  const probe = probeResults[row.id]
                  return (
                    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end' }}>
                      <Space size={6} wrap>
                        {row.active && environments.some(env => env.id === row.id) && environmentActions(row.id)}
                        <Dropdown
                          trigger={['click']}
                          menu={{
                            items: [
                              { key: 'probe', label: '探测已保存配置', disabled: Boolean(probingId), onClick: () => void probeSaved(row) },
                              { key: 'edit', label: '编辑环境', onClick: () => openEdit(row) },
                              { key: 'testbot', label: 'Testbot 运维', onClick: () => setOpsEnv(row) },
                              { type: 'divider' },
                              {
                                key: 'active',
                                label: row.active ? '停用环境' : '启用环境',
                                danger: row.active,
                                onClick: () => row.active
                                  ? modal.confirm({
                                      title: '停用环境并撤销该环境的所有 MCP 授权码？',
                                      okText: '停用',
                                      cancelText: '取消',
                                      okButtonProps: { danger: true },
                                      onOk: () => setActive(row, false),
                                    })
                                  : void setActive(row, true),
                              },
                              {
                                key: 'delete',
                                label: '删除环境',
                                danger: true,
                                onClick: () => modal.confirm({
                                  title: `删除环境「${row.name}」？`,
                                  content: '????????????????????????????????????????',
                                  okText: '确认删除',
                                  cancelText: '取消',
                                  okButtonProps: { danger: true },
                                  onOk: () => removeEnvironment(row),
                                }),
                              },
                            ],
                          }}
                        >
                          <Button size="small" icon={<EllipsisOutlined />} loading={probingId === row.id} disabled={mutating}>
                            更多
                          </Button>
                        </Dropdown>
                      </Space>
                      {probe && (
                        <div className={`tb-probe-callout ${probe.ok ? 'is-ok' : 'is-err'}`}>
                          <span>
                            {probe.ok
                              ? `连接正常 · UID ${probe.uid} · ${probe.latency_ms} ms`
                              : `${probeMessage(probe.code)}（${probe.code}）`}
                          </span>
                          {!probe.ok && (
                            <Button size="small" type="link" style={{ paddingInline: 2, height: 'auto' }}
                              disabled={Boolean(probingId)} onClick={() => void probeSaved(row)}>
                              重试
                            </Button>
                          )}
                        </div>
                      )}
                    </div>
                  )
                },
              },
            ]}
          />
        </div>
      </div>

      {tokenDialog}
      <TestbotAdminDrawer
        key={opsEnv?.id}
        environmentId={opsEnv?.id}
        environmentName={opsEnv?.name}
        session={session}
        open={Boolean(opsEnv)}
        onClose={() => setOpsEnv(undefined)}
      />
      <Modal
        className="environment-form-modal"
        title={(
          <div className="env-modal-head">
            <span className="tb-brand-mark"><DatabaseOutlined /></span>
            <div className="env-modal-head-copy">
              <span className="env-modal-head-title">
                <span>{editing ? '编辑环境配置' : '新增环境配置'}</span>
                {editing && (
                  <StatusPill tone={editing.active ? 'passed' : 'neutral'}>
                    {editing.active ? '已启用' : '已停用'}
                  </StatusPill>
                )}
              </span>
              <span className="env-modal-head-sub">
                {editing
                  ? '更新 Odoo / HRP 连接参数与登录密码（加密保存）'
                  : '登记新的 Odoo / HRP 目标环境，用于测试执行与 MCP 接入'}
              </span>
            </div>
          </div>
        )}
        open={modalOpen}
        width={660}
        okText={editing ? '保存更改' : '创建环境'}
        cancelText="取消"
        onCancel={() => setModalOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={mutating}
        okButtonProps={{ disabled: mutating }}
        destroyOnHidden
      >
        <Form
          form={form}
          layout="vertical"
          requiredMark="optional"
          onFinish={submit}
          preserve={false}
          onValuesChange={() => setProbeResult(undefined)}
        >
          <div className="env-form-stack">
            <div className="env-form-section">
              <div className="env-form-section-head">
                <span className="env-form-section-head-title"><TagOutlined /> 基础信息</span>
                <span className="tb-header-meta">{editing ? '环境 ID 创建后不可修改' : 'ID 将用于 API 与路由标识'}</span>
              </div>
              <div className="env-form-section-body">
                <Row gutter={14}>
                  <Col xs={24} sm={11}>
                    {editing ? (
                      <Form.Item label="环境 ID">
                        <div className="env-readonly-id" title={editing.id}>
                          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                            {editing.id}
                          </span>
                          <LockOutlined aria-hidden />
                        </div>
                      </Form.Item>
                    ) : (
                      <Form.Item
                        name="id"
                        label="环境 ID"
                        rules={[
                          { required: true, message: '请输入环境 ID' },
                          { pattern: /^[A-Za-z0-9][A-Za-z0-9._-]*$/, message: '仅支持字母、数字、点、下划线和连字符' },
                        ]}
                      >
                        <Input
                          className="env-input-mono"
                          prefix={<TagOutlined />}
                          maxLength={80}
                          placeholder="例如 odoo-staging"
                        />
                      </Form.Item>
                    )}
                  </Col>
                  <Col xs={24} sm={13}>
                    <Form.Item
                      name="name"
                      label="环境名称"
                      rules={[{ required: true, whitespace: true, message: '请输入环境名称' }]}
                    >
                      <Input maxLength={160} placeholder="例如 预发测试环境" />
                    </Form.Item>
                  </Col>
                </Row>
              </div>
            </div>

            <div className="env-form-section">
              <div className="env-form-section-head">
                <span className="env-form-section-head-title"><CloudServerOutlined /> 连接与认证</span>
                <span className="tb-header-meta">只读基础连接凭据</span>
              </div>
              <div className="env-form-section-body">
                {editing && (
                  <div className="env-form-notice">
                    <InfoCircleOutlined />
                    <span>修改 HRP 地址或数据库名会自动撤销该环境已签发的所有 MCP 授权码。</span>
                  </div>
                )}
                <Row gutter={14}>
                  <Col xs={24} sm={14}>
                    <Form.Item
                      name="url"
                      label="HRP 地址"
                      rules={[{ required: true, whitespace: true, message: '请输入 HRP 地址' }]}
                    >
                      <Input
                        className="env-input-mono"
                        prefix={<GlobalOutlined />}
                        maxLength={500}
                        placeholder="https://odoo.example.com"
                      />
                    </Form.Item>
                  </Col>
                  <Col xs={24} sm={10}>
                    <Form.Item
                      name="database"
                      label="数据库名"
                      rules={[{ required: true, whitespace: true, message: '请输入数据库名' }]}
                    >
                      <Input
                        className="env-input-mono"
                        prefix={<DatabaseOutlined />}
                        maxLength={128}
                        placeholder="例如 odoo_prod"
                      />
                    </Form.Item>
                  </Col>
                </Row>
                <Row gutter={14}>
                  <Col xs={24} sm={12}>
                    <Form.Item
                      name="login"
                      label="登录名"
                      rules={[{ required: true, whitespace: true, message: '请输入登录名' }]}
                    >
                      <Input prefix={<UserOutlined />} maxLength={254} placeholder="例如 bot_reader" />
                    </Form.Item>
                  </Col>
                  <Col xs={24} sm={12}>
                    <Form.Item
                      name="password"
                      label="Runner 密码"
                      rules={editing ? [] : [{ required: true, message: '请输入 Runner 密码' }]}
                    >
                      <Input.Password
                        prefix={<KeyOutlined />}
                        maxLength={1024}
                        placeholder={editing ? '留空则保留当前密码' : '输入 Runner 登录密码'}
                      />
                    </Form.Item>
                  </Col>
                </Row>

                <div className="env-form-probe-bar">
                  <div className="env-form-probe-row">
                    <span className="env-form-probe-hint">
                      <SafetyCertificateOutlined />
                      <span>密码加密后保存</span>
                    </span>
                    <Button size="small" icon={<ApiOutlined />} loading={probingForm} onClick={() => void probeForm()}>
                      测试连通性
                    </Button>
                  </div>
                  {probeResult && (
                    <div className={`tb-probe-callout ${probeResult.ok ? 'is-ok' : 'is-err'}`} style={{ marginTop: 0, maxWidth: '100%' }}>
                      <span>
                        {probeResult.ok
                          ? `连接成功 · Odoo UID ${probeResult.uid} · 延迟 ${probeResult.latency_ms} ms`
                          : `${probeMessage(probeResult.code)}（${probeResult.code}）`}
                      </span>
                    </div>
                  )}
                </div>
              </div>
            </div>

            {!editing && (
              <div className="env-form-section">
                <Collapse
                  ghost
                  items={[{
                    key: 'setup',
                    label: (
                      <span className="env-form-section-head-title">
                        <SettingOutlined /> 更多创建选项（权限与物理库）
                      </span>
                    ),
                    children: (
                      <Space direction="vertical" size={12} style={{ width: '100%' }}>
                        <Row gutter={14}>
                          <Col xs={24} sm={12}>
                            <Form.Item
                              name="physical_database"
                              label="测试物理数据库标识"
                              extra="可选，用于 Testbot E2E 写槽互斥保护。"
                            >
                              <Input
                                className="env-input-mono"
                                prefix={<DatabaseOutlined />}
                                maxLength={120}
                                placeholder="例如 pg-odoo-staging"
                              />
                            </Form.Item>
                          </Col>
                        </Row>

                        <div className="env-grant-option">
                          <Form.Item name="grant_self" valuePropName="checked" noStyle>
                            <Checkbox>创建后授予我完整环境权限</Checkbox>
                          </Form.Item>
                          <span className="env-grant-option-desc">
                            自动开通当前账号对该环境的访问、用例编辑、审批与连接检查权限。
                          </span>
                        </div>

                        <div className="env-grant-option">
                          <Form.Item name="bind_mcp_check" valuePropName="checked" noStyle>
                            <Checkbox>自动启用内置「Odoo 环境检查」MCP 绑定</Checkbox>
                          </Form.Item>
                          <span className="env-grant-option-desc">
                            创建后立即注册 environment-check MCP 绑定，方便直接通过 MCP 发起连接检查。
                          </span>
                        </div>
                      </Space>
                    ),
                  }]}
                />
              </div>
            )}
          </div>
        </Form>
      </Modal>
    </section>
  )
}
