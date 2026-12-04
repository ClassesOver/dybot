import { useEffect, useMemo, useState } from 'react'
import type { RangePickerProps } from 'antd/es/date-picker'
import { Alert, App, Button, Collapse, DatePicker, Drawer, Popconfirm, Select, Space, Typography } from 'antd'
import { DeleteOutlined, HistoryOutlined, ReloadOutlined } from '@ant-design/icons'
import { request, type Environment, type Session } from './client'
import { CodeChip, StatusPill } from './workbench-ui'
import { ScrollTable, PageLoading, PlatformHeader, SimpleEmpty } from './platform-ui'

type TraceSummary = {
  environment_id: string | null
  environment_name: string | null
  scope_id: string | null
  project: string | null
  trace_id: string
  business_description: string | null
  first_at_ms: number
  last_at_ms: number
  event_count: number
}

type TraceEvent = {
  offset: number
  timestamp?: string
  event?: string
  tool?: string
  operation?: string
  status?: string
  duration_ms?: number
  error_code?: number
  span_id?: string
  output?: unknown
  error_detail?: unknown
  [key: string]: unknown
}

type TraceGroup = { key: string; label: string; rows: TraceSummary[] }

function formatTime(value: string | number) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN')
}

function formatOutput(value: unknown) {
  if (value == null) return ''
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2)
}

function statusTone(status?: string) {
  if (status === 'ok' || status === 'passed') return 'passed' as const
  if (status === 'error' || status === 'failed') return 'failed' as const
  if (status === 'running' || status === 'pending') return 'running' as const
  return 'neutral' as const
}

export function TraceRecords({ environments, session }: { environments: Environment[]; session: Session }) {
  const { message } = App.useApp()
  const [items, setItems] = useState<TraceSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [refreshVersion, setRefreshVersion] = useState(0)
  const [environmentId, setEnvironmentId] = useState<string>()
  const [dateRange, setDateRange] = useState<RangePickerProps['value']>(null)
  const [groupBy, setGroupBy] = useState<string[]>([])
  const [error, setError] = useState<string>()
  const [selectedTrace, setSelectedTrace] = useState<TraceSummary>()
  const [selectedTraceKeys, setSelectedTraceKeys] = useState<string[]>([])
  const [events, setEvents] = useState<TraceEvent[]>([])
  const [eventsLoading, setEventsLoading] = useState(false)
  const [eventPage, setEventPage] = useState(1)
  const [eventsPerPage, setEventsPerPage] = useState(20)
  const [hasNextPage, setHasNextPage] = useState(false)

  const startMs = dateRange?.[0]?.startOf('day').valueOf()
  const endMs = dateRange?.[1]?.add(1, 'day').startOf('day').valueOf()

  useEffect(() => {
    const controller = new AbortController()
    const query = new URLSearchParams()
    if (environmentId) query.set('environment_id', environmentId)
    if (startMs !== undefined) query.set('start_ms', String(startMs))
    if (endMs !== undefined) query.set('end_ms', String(endMs))
    setLoading(true)
    request<TraceSummary[]>(`/superpowers/traces?${query}`, { signal: controller.signal })
      .then(rows => {
        if (!controller.signal.aborted) {
          setItems(rows)
          setSelectedTraceKeys(keys => keys.filter(key => rows.some(row => key ===
            `${row.environment_id ?? ''}:${row.scope_id ?? ''}:${row.trace_id}`)))
          setError(undefined)
        }
      })
      .catch((cause: Error) => {
        if (!controller.signal.aborted) setError(cause.message)
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [environmentId, endMs, refreshVersion, startMs])

  useEffect(() => {
    if (!selectedTrace) return
    const controller = new AbortController()
    const query = new URLSearchParams()
    if (selectedTrace.environment_id) query.set('environment_id', selectedTrace.environment_id)
    if (selectedTrace.scope_id) query.set('scope_id', selectedTrace.scope_id)
    query.set('after', String((eventPage - 1) * eventsPerPage))
    query.set('limit', String(eventsPerPage + 1))
    setEvents([])
    setHasNextPage(false)
    setEventsLoading(true)
    request<TraceEvent[]>(`/superpowers/traces/${encodeURIComponent(selectedTrace.trace_id)}/events?${query}`, {
      signal: controller.signal,
    }).then(rows => {
      if (!controller.signal.aborted) {
        setEvents(rows.slice(0, eventsPerPage))
        setHasNextPage(rows.length > eventsPerPage)
      }
    }).catch((cause: Error) => {
      if (!controller.signal.aborted) void message.error(cause.message)
    }).finally(() => {
      if (!controller.signal.aborted) setEventsLoading(false)
    })
    return () => controller.abort()
  }, [message, selectedTrace, eventPage, eventsPerPage])

  const groups = useMemo<TraceGroup[]>(() => {
    if (groupBy.length === 0) return [{ key: 'all', label: '', rows: items }]
    const grouped = new Map<string, TraceGroup>()
    for (const row of items) {
      const parts = groupBy.map(field => field === 'environment'
        ? { key: row.environment_id ?? '', label: row.environment_name ?? '未绑定环境', title: '环境' }
        : (() => {
          const date = new Date(row.last_at_ms)
          const key = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
          return { key, label: key, title: '日期' }
        })())
      const key = JSON.stringify(parts.map(part => part.key))
      const label = parts.map(part => `${part.title}: ${part.label}`).join(' / ')
      const group = grouped.get(key) ?? { key, label, rows: [] }
      group.rows.push(row)
      grouped.set(key, group)
    }
    return [...grouped.values()]
  }, [groupBy, items])

  const columns = [
    {
      title: '\u4e1a\u52a1\u63cf\u8ff0 / Trace ID',
      dataIndex: 'trace_id',
      render: (value: string, row: TraceSummary) => <Space direction="vertical" size={0}>
        <Button type="link" className="trace-id-button" onClick={() => { setEventPage(1); setSelectedTrace(row) }}>
          {row.business_description || '未填写业务描述'}
        </Button>
        <Typography.Text type="secondary" className="tb-mono trace-id-value">{value}</Typography.Text>
      </Space>,
    },
    {
      title: '项目范围',
      render: (_: unknown, row: TraceSummary) => row.project
        ? <span>{row.project} <CodeChip>{row.scope_id}</CodeChip></span>
        : <span className="tb-cell-secondary">未指定</span>,
    },
    { title: '开始时间', dataIndex: 'first_at_ms', width: 190, render: (value: number) => formatTime(value) },
    { title: '最近活动', dataIndex: 'last_at_ms', width: 190, render: (value: number) => formatTime(value) },
    { title: '事件数', dataIndex: 'event_count', width: 90, align: 'right' as const },
    {
      title: '操作', key: 'actions', width: 76,
      render: (_: unknown, row: TraceSummary) => <Popconfirm title="删除这条跟踪记录？"
        description="相关事件也会一起删除。" okText="删除" cancelText="取消" okButtonProps={{ danger: true }}
        onConfirm={() => { void deleteTrace(row) }}>
        <Button type="text" danger icon={<DeleteOutlined />} aria-label="删除跟踪记录" />
      </Popconfirm>,
    },
  ]

  const eventColumns = [
    { title: '时间', dataIndex: 'timestamp', width: 190, render: (value?: string) => value ? formatTime(value) : '—' },
    { title: '事件', dataIndex: 'event', width: 160, render: (value?: string) => <CodeChip>{value ?? 'event'}</CodeChip> },
    { title: '工具', dataIndex: 'tool', render: (value?: string) => <span className="tb-mono">{value ?? '—'}</span> },
    {
      title: '调用结果', dataIndex: 'output', width: 240,
      render: (value: unknown, row: TraceEvent) => {
        const detail = formatOutput(value ?? row.error_detail)
        return detail ? <Typography.Text ellipsis={{ tooltip: detail }}>{detail}</Typography.Text> : '—'
      },
    },
    {
      title: '状态', dataIndex: 'status', width: 110,
      render: (value: string | undefined, row: TraceEvent) => {
        const endEvent = row.event === 'tool.start' && row.span_id
          ? events.find(event => event.event === 'tool.end' && event.span_id === row.span_id)
          : undefined
        const status = endEvent?.status ?? value
        return status ? <StatusPill tone={statusTone(status)}>{status}</StatusPill> : '—'
      },
    },
    {
      title: '耗时', dataIndex: 'duration_ms', width: 90,
      render: (value: number | undefined, row: TraceEvent) => {
        const endEvent = row.event === 'tool.start' && row.span_id
          ? events.find(event => event.event === 'tool.end' && event.span_id === row.span_id)
          : undefined
        const duration = endEvent?.duration_ms ?? value
        return duration == null ? '—' : `${duration} ms`
      },
    },
  ]

  async function deleteTrace(row: TraceSummary) {
    const query = new URLSearchParams()
    if (row.environment_id) query.set('environment_id', row.environment_id)
    if (row.scope_id) query.set('scope_id', row.scope_id)
    try {
      await request<void>(`/superpowers/traces/${encodeURIComponent(row.trace_id)}?${query}`, {
        method: 'DELETE',
        headers: { 'X-CSRF-Token': session.csrf_token },
      })
      setRefreshVersion(value => value + 1)
      if (selectedTrace && selectedTrace.trace_id === row.trace_id
        && selectedTrace.environment_id === row.environment_id && selectedTrace.scope_id === row.scope_id) {
        setSelectedTrace(undefined)
      }
      message.success('跟踪记录已删除')
    } catch (cause) {
      message.error(cause instanceof Error ? cause.message : '删除跟踪记录失败')
    }
  }

  async function deleteSelectedTraces() {
    const selectedRows = items.filter(row => selectedTraceKeys.includes(
      `${row.environment_id ?? ''}:${row.scope_id ?? ''}:${row.trace_id}`))
    try {
      const result = await request<{ deleted_count: number }>('/superpowers/traces', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify({ traces: selectedRows.map(row => ({
          trace_id: row.trace_id,
          environment_id: row.environment_id,
          scope_id: row.scope_id,
        })) }),
      })
      if (selectedTrace && selectedRows.some(row => row.trace_id === selectedTrace.trace_id
        && row.environment_id === selectedTrace.environment_id && row.scope_id === selectedTrace.scope_id)) {
        setSelectedTrace(undefined)
      }
      setSelectedTraceKeys([])
      setRefreshVersion(value => value + 1)
      message.success(`已删除 ${result.deleted_count} 条跟踪记录`)
    } catch (cause) {
      message.error(cause instanceof Error ? cause.message : '批量删除跟踪记录失败')
    }
  }

  const traceTable = (rows: TraceSummary[]) => <ScrollTable<TraceSummary>
    rowKey={row => `${row.environment_id ?? ''}:${row.scope_id ?? ''}:${row.trace_id}`}
    size="small" className="tb-table-flush" scroll={{ x: 820 }} tableLayout="fixed"
    rowSelection={{ preserveSelectedRowKeys: true, selectedRowKeys: selectedTraceKeys,
      onChange: keys => setSelectedTraceKeys(keys as string[]) }}
    pagination={{ defaultPageSize: 10, hideOnSinglePage: true, showSizeChanger: true }}
    dataSource={rows} columns={columns} loading={loading} />

  const traceGroups = groupBy.length === 0
    ? traceTable(items)
    : <Collapse key={`${groupBy.join(':')}:${groups.map(group => group.key).join('|')}`} className="trace-groups" defaultActiveKey={groups.map(group => group.key)}
      items={groups.map(group => ({
        key: group.key,
        label: <Space><span>{group.label}</span><Typography.Text type="secondary">{group.rows.length} 条</Typography.Text></Space>,
        children: traceTable(group.rows),
      }))} />

  return <section className="tb-page management-page trace-records" aria-label="跟踪记录">
    <PlatformHeader title="跟踪记录" icon={<HistoryOutlined />} actions={<>
      <Select aria-label="筛选环境" allowClear size="small" placeholder="全部环境" value={environmentId}
        onChange={setEnvironmentId} options={environments.map(item => ({ value: item.id, label: item.name }))}
        className="trace-environment-filter" />
      <Select aria-label="分组" mode="multiple" size="small" placeholder="分组"
        value={groupBy} onChange={setGroupBy}
        options={[{ value: 'environment', label: '环境' }, { value: 'date', label: '日期' }]}
        className="trace-group-filter" maxTagCount="responsive" />
      <DatePicker.RangePicker size="small" className="trace-date-filter" value={dateRange} onChange={setDateRange} allowClear />
      {selectedTraceKeys.length > 0 && <Popconfirm title={`删除选中的 ${selectedTraceKeys.length} 条跟踪记录？`}
        description="相关事件也会一起删除。" okText="删除" cancelText="取消" okButtonProps={{ danger: true }}
        onConfirm={() => { void deleteSelectedTraces() }}>
        <Button size="small" danger icon={<DeleteOutlined />}>批量删除（{selectedTraceKeys.length}）</Button>
      </Popconfirm>}
      <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => setRefreshVersion(value => value + 1)}>刷新</Button>
    </>} />
    {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />}
    {loading && items.length === 0 ? <PageLoading /> : items.length === 0
      ? <div className="tb-panel tb-panel-body"><SimpleEmpty description={environmentId || dateRange ? '所选条件下没有跟踪记录' : '暂无跟踪记录'} />
        {(environmentId || dateRange) && <Button size="small" onClick={() => { setEnvironmentId(undefined); setDateRange(null) }}>重置筛选</Button>}
      </div>
      : <div className="trace-date-groups">{traceGroups}</div>}
    <Drawer title={selectedTrace ? <Space className="trace-drawer-title"><Typography.Text type="secondary">Trace ID</Typography.Text>
      <Typography.Text className="tb-mono" copyable={{ text: selectedTrace.trace_id }}>{selectedTrace.trace_id}</Typography.Text>
    </Space> : '跟踪详情'} open={Boolean(selectedTrace)} onClose={() => setSelectedTrace(undefined)} width="min(900px, 100vw)">
      {selectedTrace && <div className="trace-drawer-body">
        <Typography.Text type="secondary">{selectedTrace.business_description || '未填写业务描述'} · {selectedTrace.environment_name ?? '未绑定环境'}
          {selectedTrace.project ? ` · ${selectedTrace.project}` : ''} · {formatTime(selectedTrace.first_at_ms)} 至 {formatTime(selectedTrace.last_at_ms)}</Typography.Text>
        <div className="tb-subpanel trace-events-panel"><div className="tb-subpanel-head">工具调用事件（{selectedTrace.event_count}）</div>
          <ScrollTable<TraceEvent> rowKey="offset" size="small" scroll={{ x: 680 }} dataSource={events} columns={eventColumns}
            loading={eventsLoading} pagination={false} expandable={{ expandedRowRender: row => <div className="trace-event-detail">
              {row.output !== undefined && <><Typography.Text strong>工具返回</Typography.Text><pre className="trace-event-json">{formatOutput(row.output)}</pre></>}
              {row.error_detail !== undefined && <><Typography.Text strong type="danger">错误详情</Typography.Text><pre className="trace-event-json">{String(row.error_detail)}</pre></>}
              <Typography.Text type="secondary">事件原始数据</Typography.Text>
              <pre className="trace-event-json">{JSON.stringify(row, null, 2)}</pre>
            </div> }}
            locale={{ emptyText: <SimpleEmpty description="没有事件" /> }} />
        </div>
        {(eventPage > 1 || hasNextPage || eventsPerPage !== 20) && <Space>
          <Button disabled={eventsLoading || eventPage === 1} onClick={() => setEventPage(page => page - 1)}>上一页</Button>
          第 {eventPage} 页
          <Button disabled={eventsLoading || !hasNextPage} onClick={() => setEventPage(page => page + 1)}>下一页</Button>
          <Select aria-label="每页事件数" value={eventsPerPage} options={[10, 20, 50, 100].map(value => ({ value, label: `${value} 条/页` }))}
            onChange={value => { setEventPage(1); setEventsPerPage(value) }} />
        </Space>}
      </div>}
    </Drawer>
  </section>
}
