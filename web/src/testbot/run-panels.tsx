import { useEffect, useMemo, useRef, useState } from 'react'
import { Alert, Button, Card, Checkbox, Form, Input, Select, Space, Spin, Timeline, Typography } from 'antd'
import { DatabaseOutlined, ReloadOutlined } from '@ant-design/icons'
import type { TestbotApiRequest } from '../run-artifacts'
import {
  StatusPill, eventLabels, eventSummary, executorLabels,
  type Environment, type RunLogChunk, type RunLogsResponse, type ScriptOption, type TestRunEvent, type TestTarget,
} from './types'

export function RunTimeline({ runId, request, version }: { runId: string; request: TestbotApiRequest; version: number }) {
  const [events, setEvents] = useState<TestRunEvent[]>()
  const [error, setError] = useState<string>()
  useEffect(() => {
    setEvents(undefined)
    setError(undefined)
  }, [runId])

  useEffect(() => {
    const controller = new AbortController()
    setError(undefined)
    request<{ run_id: string; events: TestRunEvent[] }>(
      '/test-runs/' + encodeURIComponent(runId) + '/events',
      { signal: controller.signal },
    ).then(result => {
      if (!controller.signal.aborted) {
        setEvents(result.events)
        setError(undefined)
      }
    }).catch((cause: Error) => {
      if (!controller.signal.aborted) setError(cause.message)
    })
    return () => controller.abort()
  }, [request, runId, version])

  const maxRpcMs = useMemo(() => Math.max(
    1,
    ...(events ?? [])
      .filter(item => item.kind === 'odoo_rpc_call')
      .map(item => Number(item.details.duration_ms ?? 0)),
  ), [events])

  return <Card size="small" title="运行时间线" style={{ marginTop: 12 }}>
    {error && <Alert type="error" message={error} showIcon />}
    {!events && !error && <Spin size="small" aria-label="正在读取运行事件" />}
    {events && events.length > 0 && <Timeline items={events.map(event => {
      const isRpc = event.kind === 'odoo_rpc_call'
      const rpcFailed = isRpc && event.details.status === 'error'
      const rpcMs = Number(event.details.duration_ms ?? 0)
      return {
        color: event.kind === 'run_finished'
          ? (event.details.result === 'passed' ? 'green' : event.details.result === 'cancelled' ? 'gray'
            : event.details.result === 'unverified' ? 'gold' : 'red')
          : rpcFailed || event.kind === 'write_claim_expired' || event.kind === 'runner_claim_rejected' ? 'red'
            : event.kind === 'reconciliation_requested' || event.kind === 'cancellation_requested' ? 'gold' : 'blue',
        children: <>
          <Space size={6} wrap>
            <Typography.Text strong>{eventLabels[event.kind] ?? event.kind}</Typography.Text>
            <Typography.Text type="secondary">
              {new Date(event.occurred_at_ms).toLocaleString()}
            </Typography.Text>
            {isRpc && <span className="tb-rpc-bar-track" aria-hidden>
              <span className={`tb-rpc-bar-fill${rpcFailed ? ' is-error' : ''}`}
                style={{ width: `${Math.max(8, Math.round((rpcMs / maxRpcMs) * 100))}%` }} />
            </span>}
          </Space>
          {eventSummary(event) && <div>{eventSummary(event)}</div>}
          {event.attempt_id && <Typography.Text type="secondary" code>
            尝试 {event.attempt_id.slice(0, 12)}
          </Typography.Text>}
        </>,
      }
    })} />}
    {events?.length === 0 && <Typography.Text type="secondary">暂无运行事件</Typography.Text>}
  </Card>
}

export function RunLiveLogs({
  runId, status, request,
}: {
  runId: string
  status: string
  request: TestbotApiRequest
}) {
  const [chunks, setChunks] = useState<RunLogChunk[]>([])
  const [totalBytes, setTotalBytes] = useState(0)
  const [error, setError] = useState<string>()
  const [loading, setLoading] = useState(true)
  const [refreshTick, setRefreshTick] = useState(0)
  const [wrapLines, setWrapLines] = useState(true)
  const seqRef = useRef(0)
  const preRef = useRef<HTMLPreElement>(null)
  const followTail = useRef(true)
  const isActive = status === 'test_staged' || status === 'test_running' || status === 'test_cancelling' || status === 'test_queued'

  useEffect(() => {
    seqRef.current = 0
    followTail.current = true
    setChunks([])
    setTotalBytes(0)
    setError(undefined)
    setLoading(true)
  }, [runId])

  useEffect(() => {
    let active = true
    let polling = false
    const controller = new AbortController()

    async function poll() {
      if (polling) return
      polling = true
      try {
        let latestSequence = seqRef.current
        do {
          const res = await request<RunLogsResponse>(
            `/test-runs/${encodeURIComponent(runId)}/logs?after_sequence=${seqRef.current}`,
            { signal: controller.signal },
          )
          if (!active || controller.signal.aborted) return
          if (res.chunks.length > 0) {
            seqRef.current = res.next_sequence
            setChunks(prev => [...prev, ...res.chunks])
          }
          latestSequence = res.latest_sequence
          setTotalBytes(res.total_bytes)
        } while (!isActive && seqRef.current < latestSequence && res.chunks.length > 0)
        setError(undefined)
      } catch (cause) {
        if (active && !controller.signal.aborted) setError((cause as Error).message)
      } finally {
        polling = false
        if (active && !controller.signal.aborted) setLoading(false)
      }
    }

    void poll()
    if (!isActive) return () => { active = false; controller.abort() }
    const timer = window.setInterval(() => { void poll() }, 2000)
    return () => {
      active = false
      window.clearInterval(timer)
      controller.abort()
    }
  }, [isActive, refreshTick, request, runId])

  const combinedText = useMemo(() => chunks.map(c => c.content).join(''), [chunks])

  useEffect(() => {
    if (preRef.current && isActive && followTail.current) {
      preRef.current.scrollTop = preRef.current.scrollHeight
    }
  }, [combinedText, isActive])

  return <div className="tb-terminal" style={{ marginTop: 4 }}>
    <div className="tb-terminal-bar">
      <Space size={8} wrap>
        <span style={{ fontWeight: 600, color: '#f1f5f9' }}>实时执行日志</span>
        {isActive
          ? <StatusPill tone="running">实时拉取中</StatusPill>
          : <span className="tb-rev-chip" style={{ background: '#1e293b', color: '#94a3b8' }}>已归档分片</span>}
        {totalBytes > 0 && <span style={{ color: '#94a3b8', fontSize: 11.5 }}>
          {totalBytes < 1024 ? `${totalBytes} B` : `${(totalBytes / 1024).toFixed(1)} KB`}
        </span>}
      </Space>
      <Space size={8} wrap>
        <Button size="small" type="text" style={{ color: wrapLines ? '#5eead4' : '#94a3b8', fontSize: 11.5 }}
          onClick={() => setWrapLines(v => !v)}>
          {wrapLines ? '自动换行：开' : '自动换行：关'}
        </Button>
        {combinedText && <Typography.Text style={{ color: '#cbd5e1', fontSize: 12 }} copyable={{ text: combinedText }}>复制日志</Typography.Text>}
        <Button size="small" type="text" style={{ color: '#cbd5e1' }} icon={<ReloadOutlined />} loading={loading}
          onClick={() => { setLoading(true); setRefreshTick(v => v + 1) }}>刷新</Button>
      </Space>
    </div>
    {error && <Alert type="error" showIcon message={error} style={{ margin: 10 }} />}
    {combinedText ? <pre ref={preRef} className="tb-terminal-pre" tabIndex={0} aria-label="执行日志"
      onScroll={event => {
        const panel = event.currentTarget
        followTail.current = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 8
      }}
      style={{ whiteSpace: wrapLines ? 'pre-wrap' : 'pre' }}>{combinedText}</pre> : <div style={{ padding: '20px 14px', color: '#94a3b8', fontSize: 12.5 }}>
      {loading ? '正在拉取实时日志…' : '暂无实时流式日志分片（只读检查任务或完结后可在「报告与制品」查看完整 pytest.log）'}
    </div>}
  </div>
}

export function BatchComposer({ environment, request, targets, onTargetsChange, limit, busy }: {
  environment: Environment
  request: TestbotApiRequest
  targets: TestTarget[]
  onTargetsChange: (targets: TestTarget[]) => void
  limit: number
  busy: boolean
}) {
  const [scripts, setScripts] = useState<ScriptOption[]>([])
  const [catalogError, setCatalogError] = useState<string>()
  const [loading, setLoading] = useState(true)
  const [catalogVersion, setCatalogVersion] = useState(0)
  const [filterText, setFilterText] = useState('')
  const autoSeededEnv = useRef<string>()

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setCatalogError(undefined)
    request<ScriptOption[]>(`/environments/${encodeURIComponent(environment.id)}/test-scripts`, { signal: controller.signal })
      .then(items => {
        if (controller.signal.aborted) return
        setScripts(items)
        if (autoSeededEnv.current !== environment.id && targets.length === 0 && items.length > 0) {
          autoSeededEnv.current = environment.id
          onTargetsChange(items.slice(0, limit).map(s => ({
            environment_id: environment.id,
            script_id: s.script_id,
            revision: s.revision,
          })))
        }
      })
      .catch((error: Error) => { if (!controller.signal.aborted) setCatalogError(error.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [catalogVersion, environment.id, limit, onTargetsChange, request, targets.length])

  const scriptKey = (script: Pick<TestTarget, 'script_id' | 'revision'>) =>
    JSON.stringify([script.script_id, script.revision])
  const selectedKeys = new Set(targets.map(scriptKey))

  const options = new Map(targets.map(target => [scriptKey(target), {
    label: `${target.script_id} @ ${target.revision}`,
    target,
  }]))
  for (const script of scripts) {
    options.set(scriptKey(script), {
      label: `${script.script_id} @ ${script.revision} · ${executorLabels[script.executor]?.label ?? script.executor}`,
      target: { environment_id: environment.id, script_id: script.script_id, revision: script.revision },
    })
  }

  const visibleScripts = scripts.filter(s => {
    const q = filterText.trim().toLowerCase()
    if (!q) return true
    return s.script_id.toLowerCase().includes(q)
      || (s.path ?? '').toLowerCase().includes(q)
      || s.executor.toLowerCase().includes(q)
  })

  return <div className="tb-composer">
    <div className="tb-composer-context">
      <Space size={6}>
        <DatabaseOutlined style={{ color: 'var(--tb-accent)' }} />
        <Typography.Text type="secondary">执行环境</Typography.Text>
      </Space>
      <Space size={6}>
        <Typography.Text strong>{environment.name}</Typography.Text>
        <span className="tb-rev-chip">{environment.id}</span>
      </Space>
    </div>
    {catalogError && <Alert type="error" showIcon message="脚本目录加载失败" description={catalogError}
      action={<Button size="small" onClick={() => setCatalogVersion(value => value + 1)}>重试</Button>} />}
    <div className="tb-composer-field">
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, marginBottom: 6 }}>
        <label htmlFor="tb-batch-scripts" style={{ margin: 0 }}>
          脚本清单（已选 {targets.length}/{limit}）
        </label>
        {scripts.length > 0 && <div className="tb-quick-chips">
          <button type="button" className="tb-quick-chip" disabled={busy} onClick={() => {
            onTargetsChange(scripts.slice(0, limit).map(s => ({
              environment_id: environment.id, script_id: s.script_id, revision: s.revision,
            })))
          }}>全选 ({Math.min(scripts.length, limit)})</button>
          {scripts.some(s => s.executor === 'odoo_e2e_pytest') && (
            <button type="button" className="tb-quick-chip" disabled={busy} onClick={() => {
              onTargetsChange(scripts.filter(s => s.executor === 'odoo_e2e_pytest').slice(0, limit).map(s => ({
                environment_id: environment.id, script_id: s.script_id, revision: s.revision,
              })))
            }}>仅 Odoo E2E</button>
          )}
          <button type="button" className="tb-quick-chip" disabled={busy || targets.length === 0}
            onClick={() => onTargetsChange([])}>清空</button>
        </div>}
      </div>

      {scripts.length > 5 && (
        <Input size="small" allowClear placeholder="筛选脚本路径或执行器…" value={filterText}
          onChange={e => setFilterText(e.target.value)} style={{ marginBottom: 6 }} />
      )}

      {scripts.length > 0 ? (
        <div className="tb-script-checklist" role="group" aria-label="脚本勾选清单">
          {visibleScripts.map(s => {
            const key = scriptKey(s)
            const checked = selectedKeys.has(key)
            return <label key={key} className={`tb-script-check-row ${checked ? 'is-checked' : ''}`}>
              <Checkbox checked={checked} disabled={busy || (!checked && targets.length >= limit)}
                onChange={e => {
                  if (e.target.checked) {
                    if (targets.length < limit) {
                      onTargetsChange([...targets, {
                        environment_id: environment.id, script_id: s.script_id, revision: s.revision,
                      }])
                    }
                  } else {
                    onTargetsChange(targets.filter(t => scriptKey(t) !== key))
                  }
                }} />
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ fontSize: 12.5, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  <code>{s.path || s.script_id}</code>
                </div>
                <div style={{ fontSize: 11.5, color: 'var(--tb-ink-muted)' }}>
                  修订 {s.revision} · {executorLabels[s.executor]?.label ?? s.executor}
                </div>
              </div>
            </label>
          })}
        </div>
      ) : (
        <Select
          id="tb-batch-scripts"
          mode="multiple"
          showSearch
          allowClear
          maxCount={limit}
          optionFilterProp="label"
          placeholder={loading ? '正在加载脚本…' : '暂无可用脚本，请先在「业务用例」一键生成或在「自动化脚本」新建'}
          disabled={busy}
          loading={loading}
          notFoundContent={loading ? '正在加载脚本…' : catalogError ? '目录暂不可用' : '暂无可用脚本'}
          value={targets.map(scriptKey)}
          optionLabelProp="selection"
          options={Array.from(options, ([value, { label, target }]) => ({
            value, label, selection: `${target.script_id} @ ${target.revision}`,
          }))}
          onChange={(values: string[]) => onTargetsChange(values.flatMap(value => {
            const option = options.get(value)
            return option ? [option.target] : []
          }))}
        />
      )}
    </div>
    {catalogError && <Form layout="vertical" disabled={busy || targets.length >= limit}
      onFinish={({ script_id, revision }: { script_id: string; revision: string }) => {
        const target = { environment_id: environment.id, script_id: script_id.trim(), revision: revision.trim() }
        if (targets.length < limit && !options.has(scriptKey(target))) onTargetsChange([...targets, target])
      }}>
      <div className="tb-composer-manual">
        <Form.Item name="script_id" label="脚本编号" rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={80} />
        </Form.Item>
        <Form.Item name="revision" label="修订" rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={80} />
        </Form.Item>
      </div>
      <Button htmlType="submit">按编号添加</Button>
    </Form>}
  </div>
}
