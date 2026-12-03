import { useEffect, useMemo, useState } from 'react'
import {
  ApiOutlined, AppstoreOutlined, CloudServerOutlined, CodeOutlined, CopyOutlined,
  InfoCircleOutlined, ReloadOutlined, SearchOutlined, ToolOutlined,
} from '@ant-design/icons'
import { Alert, App, Button, Empty, Input, Modal, Space, Table, Typography } from 'antd'
import { request } from './client'
import { CodeChip, StatusPill, type PillTone } from './workbench-ui'

type Binding = {
  id: string
  environment_name: string
  enabled: boolean
  revision: number
  release?: { version: string; host_verified: boolean } | null
}

type MCPCall = {
  id: string
  binding_id: string
  binding_revision: number
  plugin_version: string | null
  http_method: string
  rpc_method: string | null
  tool_name: string | null
  status_code: number
  duration_ms: number
  created_at_ms: number
}

function httpStatusTone(code: number): PillTone {
  if (code >= 200 && code < 300) return 'passed'
  if (code >= 400 && code < 500) return 'warn'
  if (code >= 500) return 'failed'
  return 'neutral'
}

function McpCallHistory({ bindingId }: { bindingId: string }) {
  const [items, setItems] = useState<MCPCall[]>()
  const [error, setError] = useState<string>()
  const [refresh, setRefresh] = useState(0)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    request<MCPCall[]>(`/mcp/bindings/${encodeURIComponent(bindingId)}/calls?limit=50`, {
      signal: controller.signal,
    }).then(rows => {
      if (!controller.signal.aborted) {
        setItems(rows)
        setError(undefined)
      }
    }).catch((cause: Error) => {
      if (!controller.signal.aborted) setError(cause.message)
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false)
    })
    return () => controller.abort()
  }, [bindingId, refresh])

  return (
    <div className="tb-subpanel">
      <div className="tb-subpanel-head">
        <span>最近调用记录{items ? ` (${items.length})` : ''}</span>
        <Button size="small" type="text" icon={<ReloadOutlined />} loading={loading}
          onClick={() => setRefresh(value => value + 1)}>
          刷新调用记录
        </Button>
      </div>
      {error && <div style={{ padding: 10 }}><Alert type="error" message={error} showIcon /></div>}
      <Table<MCPCall>
        rowKey="id"
        size="small"
        pagination={false}
        dataSource={items}
        loading={loading}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无调用记录" /> }}
        columns={[
          {
            title: '时间',
            dataIndex: 'created_at_ms',
            width: 170,
            render: (value: number) => <span className="tb-cell-secondary">{new Date(value).toLocaleString('zh-CN')}</span>,
          },
          {
            title: '修订',
            dataIndex: 'binding_revision',
            width: 72,
            render: (value: number) => <CodeChip>r{value}</CodeChip>,
          },
          {
            title: '插件版本',
            dataIndex: 'plugin_version',
            width: 110,
            render: (value: string | null) => value ? <CodeChip>{value}</CodeChip> : <span className="tb-cell-secondary">—</span>,
          },
          {
            title: '方法 / 工具',
            render: (_, row) => <span className="tb-mono">{row.tool_name ?? row.rpc_method ?? row.http_method}</span>,
          },
          {
            title: '状态',
            dataIndex: 'status_code',
            width: 88,
            render: (code: number) => <StatusPill tone={httpStatusTone(code)}>{code}</StatusPill>,
          },
          {
            title: '耗时',
            dataIndex: 'duration_ms',
            width: 96,
            align: 'right',
            render: (value: number) => <span className="tb-mono tb-cell-secondary">{value} ms</span>,
          },
        ]}
      />
    </div>
  )
}

type Category = {
  id: string
  name: string
  services: { id: string; name: string; source: string; bindings: Binding[] }[]
}

type Tool = { name: string; description: string }

type Entry = {
  key: string
  name: string
  category: string
  source: string
  path: string
  deployments?: Binding[]
  tools?: Tool[]
}

type SourceFilter = 'all' | 'builtin' | 'upstream'

export function McpCatalog() {
  const { message } = App.useApp()
  const [entries, setEntries] = useState<Entry[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string>()
  const [revision, setRevision] = useState(0)
  const [query, setQuery] = useState('')
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>('all')
  const [expanded, setExpanded] = useState<readonly React.Key[]>([])
  const [configEntry, setConfigEntry] = useState<Entry>()

  useEffect(() => {
    const controller = new AbortController()
    const options = { signal: controller.signal }
    setLoading(true)
    Promise.allSettled([
      request<Category[]>('/mcp/catalog', options),
      request<Tool[]>('/mcp/testbot/tools', options),
    ]).then(([catalog, tools]) => {
      if (controller.signal.aborted) return
      const rows: Entry[] = []
      const errors: string[] = []
      if (tools.status === 'fulfilled') {
        rows.push({
          key: 'testbot',
          name: 'Testbot',
          category: '业务测试',
          source: 'builtin',
          path: '/mcp',
          tools: tools.value,
        })
      } else {
        errors.push('Testbot 工具加载失败：' + tools.reason.message)
      }
      rows.push({
        key: 'environment-check',
        name: 'Odoo 环境检查',
        category: '环境检查',
        source: 'builtin',
        path: '/mcp',
        tools: [{ name: 'environment_check_start', description: '提交当前授权环境的只读连接检查。' }],
      })
      if (catalog.status === 'fulfilled') {
        for (const category of catalog.value) {
          for (const service of category.services) {
            if (service.source === 'upstream') {
              rows.push({
                key: 'service:' + service.id,
                name: service.name,
                category: category.name,
                source: service.source,
                deployments: service.bindings,
                path: '/mcp?service_id=' + encodeURIComponent(service.id),
              })
            }
          }
        }
      } else {
        errors.push('外部服务加载失败：' + catalog.reason.message)
      }
      setEntries(rows)
      setError(errors.join('；'))
      setLoading(false)
    })
    return () => controller.abort()
  }, [revision])

  const stats = useMemo(() => {
    const builtin = entries.filter(item => item.source === 'builtin')
    const upstream = entries.filter(item => item.source === 'upstream')
    const totalTools = builtin.reduce((sum, item) => sum + (item.tools?.length ?? 0), 0)
    const totalBindings = upstream.reduce((sum, item) => sum + (item.deployments?.length ?? 0), 0)
    const activeBindings = upstream.reduce(
      (sum, item) => sum + (item.deployments?.filter(b => b.enabled).length ?? 0),
      0,
    )
    return {
      total: entries.length,
      builtinCount: builtin.length,
      upstreamCount: upstream.length,
      totalTools,
      totalBindings,
      activeBindings,
    }
  }, [entries])

  const term = query.trim().toLowerCase()
  useEffect(() => {
    setExpanded(term
      ? entries.filter(entry => entry.tools?.some(tool =>
          (tool.name + ' ' + tool.description).toLowerCase().includes(term),
        )).map(entry => entry.key)
      : [])
  }, [entries, term])
  const matches = (value: string) => value.toLowerCase().includes(term)
  const visible = entries.flatMap(entry => {
    if (sourceFilter !== 'all' && entry.source !== sourceFilter) return []
    if (!term || [entry.name, entry.category].some(matches)) return [entry]
    const tools = entry.tools?.filter(tool => matches(tool.name) || matches(tool.description))
    return tools?.length ? [{ ...entry, tools }] : []
  })

  return (
    <section className="tb-page management-page" aria-label="MCP 管理">
      <header className="tb-module-header">
        <h1 className="tb-brand">
          <span className="tb-brand-mark"><ApiOutlined /></span>
          <span>MCP 管理</span>
        </h1>
        <nav className="tb-side-nav" aria-label="筛选 MCP 服务来源">
          {([
            ['all', '全部服务', stats.total],
            ['builtin', '平台内置', stats.builtinCount],
            ['upstream', '外部服务', stats.upstreamCount],
          ] as const).map(([key, label, count]) => (
            <button
              key={key}
              type="button"
              className={sourceFilter === key ? 'is-active' : ''}
              aria-pressed={sourceFilter === key}
              onClick={() => setSourceFilter(key)}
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
            aria-label="搜索 MCP 目录"
            placeholder="搜索服务、分类或工具"
            allowClear
            value={query}
            onChange={event => setQuery(event.target.value)}
          />
          <Button size="small" icon={<ReloadOutlined />} loading={loading}
            onClick={() => setRevision(value => value + 1)}>
            刷新目录
          </Button>
        </div>
      </header>

      <div className="tb-stat-strip">
        <div className="tb-stat-item">
          <div className="tb-stat-copy">
            <span className="tb-stat-label"><AppstoreOutlined /> 已注册服务</span>
            <span className="tb-stat-sub">内置 {stats.builtinCount} · 外部 {stats.upstreamCount}</span>
          </div>
          <span className="tb-stat-value">{stats.total}</span>
        </div>
        <div className="tb-stat-item">
          <div className="tb-stat-copy">
            <span className="tb-stat-label"><ToolOutlined /> 平台内置工具</span>
            <span className="tb-stat-sub">通过 /mcp 统一入口调用</span>
          </div>
          <span className="tb-stat-value is-accent">{stats.totalTools}</span>
        </div>
        <div className="tb-stat-item">
          <div className="tb-stat-copy">
            <span className="tb-stat-label"><CloudServerOutlined /> 外部环境绑定</span>
            <span className="tb-stat-sub">已启用 {stats.activeBindings} / 共 {stats.totalBindings} 个绑定</span>
          </div>
          <span className={`tb-stat-value${stats.activeBindings > 0 ? ' is-passed' : ' is-muted'}`}>
            {stats.activeBindings}
          </span>
        </div>
      </div>

      <div className="tb-info-bar">
        <span className="tb-info-bar-left">
          <InfoCircleOutlined />
          <span>复制服务地址或点击「接入配置」，使用目标环境的 MCP 授权码即可连接外部客户端。</span>
        </span>
        <Space size={10}>
          <span className="tb-header-meta">当前显示 {visible.length} 个服务</span>
          {visible.length > 0 && (
            <Button
              size="small"
              type="text"
              style={{ fontSize: 12, paddingInline: 6 }}
              onClick={() => setExpanded(expanded.length >= visible.length ? [] : visible.map(item => item.key))}
            >
              {expanded.length >= visible.length ? '收起全部' : '展开全部'}
            </Button>
          )}
        </Space>
      </div>

      {error && (
        <div className="tb-panel-body" style={{ paddingBottom: 0 }}>
          <Alert type="error" message={error} showIcon />
        </div>
      )}

      <div className="tb-panel" style={{ borderBottom: 0 }}>
        <Table<Entry>
          rowKey="key"
          className="tb-table-flush"
          size="small"
          loading={loading}
          dataSource={visible}
          scroll={{ x: 760 }}
          pagination={{ pageSize: 12, hideOnSinglePage: true }}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={term || sourceFilter !== 'all' ? '没有匹配的服务或工具' : '暂无可查看的服务'}
              >
                {(term || sourceFilter !== 'all') && (
                  <Button size="small" onClick={() => { setQuery(''); setSourceFilter('all'); setExpanded([]) }}>
                    重置筛选
                  </Button>
                )}
              </Empty>
            ),
          }}
          columns={[
            {
              title: '服务名称',
              dataIndex: 'name',
              render: (name: string, row) => (
                <div className="tb-cell-stack">
                  <span className="tb-cell-primary">{name}</span>
                  <span className="tb-cell-secondary">
                    {row.tools
                      ? `${row.tools.length} 个可用工具`
                      : `${row.deployments?.length ?? 0} 个环境部署`}
                  </span>
                </div>
              ),
            },
            {
              title: '分类',
              dataIndex: 'category',
              width: 140,
              render: (value: string) => <span className="tb-cell-secondary" style={{ color: 'var(--tb-ink-secondary)' }}>{value}</span>,
            },
            {
              title: '来源',
              dataIndex: 'source',
              width: 120,
              render: (value: string) => (
                <StatusPill tone={value === 'builtin' ? 'accent' : 'running'} dot={false}>
                  {value === 'builtin' ? '平台内置' : value === 'upstream' ? '外部服务' : value}
                </StatusPill>
              ),
            },
            {
              title: '状态',
              width: 112,
              render: (_, row) => {
                if (!row.deployments) return <StatusPill tone="passed">已注册</StatusPill>
                if (row.deployments.length === 0) return <StatusPill tone="neutral">未部署</StatusPill>
                const disabled = row.deployments.every(item => !item.enabled)
                return (
                  <StatusPill tone={disabled ? 'neutral' : 'passed'}>
                    {disabled ? '已停用' : '已启用'}
                  </StatusPill>
                )
              },
            },
            {
              title: '客户端连接',
              render: (_, row) => row.deployments && !row.deployments.some(item => item.enabled)
                ? <span className="tb-cell-secondary">—</span>
                : (
                  <Space size={8} wrap>
                    <Typography.Text
                      className="tb-endpoint-code"
                      code
                      copyable={{ text: window.location.origin + row.path }}
                    >
                      {row.path}
                    </Typography.Text>
                    <Button
                      size="small"
                      icon={<CodeOutlined />}
                      onClick={() => setConfigEntry(row)}
                    >
                      接入配置
                    </Button>
                  </Space>
                ),
            },
          ]}
          expandable={{
            expandedRowKeys: expanded,
            onExpandedRowsChange: setExpanded,
            expandedRowRender: row => row.tools ? (
              <div className="tb-subpanel">
                <div className="tb-subpanel-head">
                  <span>工具清单 ({row.tools.length})</span>
                </div>
                <Table<Tool>
                  rowKey="name"
                  size="small"
                  dataSource={row.tools}
                  pagination={{ pageSize: 10, hideOnSinglePage: true, showTotal: count => `共 ${count} 个工具` }}
                  columns={[
                    {
                      title: '工具名称',
                      dataIndex: 'name',
                      width: 280,
                      render: (name: string) => (
                        <Typography.Text className="tb-endpoint-code" code copyable>{name}</Typography.Text>
                      ),
                    },
                    { title: '用途', dataIndex: 'description' },
                  ]}
                />
              </div>
            ) : (
              <div className="tb-subpanel">
                <div className="tb-subpanel-head">
                  <span>环境部署绑定 ({row.deployments?.length ?? 0})</span>
                  <span className="tb-header-meta">展开绑定行可查看调用记录</span>
                </div>
                <Table<Binding>
                  rowKey="id"
                  size="small"
                  pagination={false}
                  dataSource={row.deployments}
                  locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无环境部署绑定" /> }}
                  columns={[
                    {
                      title: '部署环境',
                      dataIndex: 'environment_name',
                      render: (value: string) => <span className="tb-cell-primary" style={{ fontSize: 12.5 }}>{value}</span>,
                    },
                    {
                      title: '状态',
                      dataIndex: 'enabled',
                      width: 104,
                      render: (enabled: boolean) => (
                        <StatusPill tone={enabled ? 'passed' : 'neutral'}>
                          {enabled ? '已启用' : '已停用'}
                        </StatusPill>
                      ),
                    },
                    {
                      title: '修订',
                      dataIndex: 'revision',
                      width: 80,
                      render: (rev: number) => <CodeChip>r{rev}</CodeChip>,
                    },
                    {
                      title: '生效制品',
                      width: 130,
                      render: (_, item) => item.release?.version
                        ? <CodeChip>{item.release.version}</CodeChip>
                        : <span className="tb-cell-secondary">—</span>,
                    },
                    {
                      title: '宿主版本',
                      width: 110,
                      render: (_, item) => item.release ? (
                        <StatusPill tone={item.release.host_verified ? 'passed' : 'warn'} dot={false}>
                          {item.release.host_verified ? '已核验' : '未核验'}
                        </StatusPill>
                      ) : <span className="tb-cell-secondary">—</span>,
                    },
                  ]}
                  expandable={{ expandedRowRender: item => <McpCallHistory bindingId={item.id} /> }}
                />
              </div>
            ),
          }}
        />
      </div>

      <Modal
        className="environment-form-modal"
        open={Boolean(configEntry)}
        width={600}
        title={configEntry && (
          <div className="env-modal-head">
            <span className="tb-brand-mark"><CodeOutlined /></span>
            <div className="env-modal-head-copy">
              <span className="env-modal-head-title">
                <span>MCP 客户端接入配置</span>
                <CodeChip>{configEntry.name}</CodeChip>
              </span>
              <span className="env-modal-head-sub">复制配置片段并替换目标环境的 MCP 授权码即可连接</span>
            </div>
          </div>
        )}
        footer={configEntry && (
          <Space>
            <Button onClick={() => setConfigEntry(undefined)}>关闭</Button>
            <Button
              type="primary"
              icon={<CopyOutlined />}
              onClick={() => {
                const serverKey = configEntry.key.replace(/^service:/, 'dybot-')
                const snippet = JSON.stringify({
                  mcpServers: {
                    [serverKey]: {
                      url: window.location.origin + configEntry.path,
                      headers: { Authorization: 'Bearer <ENV_MCP_TOKEN>' },
                    },
                  },
                }, null, 2)
                void navigator.clipboard.writeText(snippet)
                  .then(() => { void message.success('已复制 MCP 客户端 JSON 配置') })
                  .catch(() => { void message.error('复制失败，请手动复制下方配置') })
              }}
            >
              复制 JSON 配置
            </Button>
          </Space>
        )}
        onCancel={() => setConfigEntry(undefined)}
      >
        {configEntry && (() => {
          const serverKey = configEntry.key.replace(/^service:/, 'dybot-')
          const fullUrl = window.location.origin + configEntry.path
          const snippet = JSON.stringify({
            mcpServers: {
              [serverKey]: {
                url: fullUrl,
                headers: { Authorization: 'Bearer <ENV_MCP_TOKEN>' },
              },
            },
          }, null, 2)
          return (
            <div className="env-form-stack">
              <div className="env-form-notice" style={{ marginBottom: 0 }}>
                <InfoCircleOutlined />
                <span>请前往「环境管理」为目标环境签发 MCP 授权码，并替换下方配置中的 <code>&lt;ENV_MCP_TOKEN&gt;</code>。</span>
              </div>
              <div className="env-form-section">
                <div className="env-form-section-head">
                  <span className="env-form-section-head-title"><ApiOutlined /> 服务端点</span>
                </div>
                <div className="env-form-section-body">
                  <Typography.Text className="tb-endpoint-code" code copyable={{ text: fullUrl }}>
                    {fullUrl}
                  </Typography.Text>
                </div>
              </div>
              <div className="tb-terminal">
                <div className="tb-terminal-bar">
                  <span>mcpServers JSON</span>
                  <span style={{ color: '#94a3b8', fontSize: 11 }}>Streamable HTTP</span>
                </div>
                <pre className="tb-terminal-pre" style={{ maxHeight: 240 }}>{snippet}</pre>
              </div>
            </div>
          )
        })()}
      </Modal>
    </section>
  )
}
