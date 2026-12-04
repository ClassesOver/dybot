import { ScrollTable, SimpleEmpty, WorkbenchPanelHeader } from '../platform-ui'
import { useState, type ReactNode } from 'react'
import {
  Alert, Button, Card, Drawer, Input, Space, Switch, Tabs, Tooltip, Typography,
} from 'antd'
import { CopyOutlined, FileTextOutlined, HistoryOutlined, ReloadOutlined } from '@ant-design/icons'
import { RunArtifacts, type TestbotApiRequest } from '../run-artifacts'
import { RunLiveLogs, RunTimeline } from './run-panels'
import {
  CoverageBar, StatusPill, attemptOutcomeLabels, displayTestValue, executorLabels, formatRelativeTime, issueInspectorTab, issueText,
  statusPillTone, testResultLabels, testRunLabels,
  type BatchDiff, type BatchDiffItem, type BatchSummary, type BatchTrace, type RunFilter, type TestBatch,
  type TestRun, type TraceRun,
} from './types'

export type DiffRow = BatchDiffItem & { category: string }

function nonPassingFirst(a: { status: string }, b: { status: string }) {
  return Number(a.status === 'passed') - Number(b.status === 'passed')
}

export function TestbotRunsView({
  batch, hasInFlightRuns, autoRefresh, onAutoRefreshChange,
  onSelectBatch, onRefreshBatch, busy,
  recentBatches, recentBatchesLoading, recentBatchesError, hasMoreRecentBatches, onLoadMoreBatches,
  batchCoverage, trace, traceError, diagnosticSummary, conclusionBanner,
  batchDiff, batchDiffError, diffRows,
  runFilter, onRunFilterChange, visibleTraceRuns,
  focusedRun, focusedTrace,
  inspectorTab, onInspectorTabChange, onlyAbnormalAssertions, onOnlyAbnormalAssertionsChange,
  environmentNames, request, traceVersion,
  onFocusRun, onCancelWorkflowBatch, onRerunWorkflowBatch,
  canAdmin, onOpenAdminOps,
}: {
  batch?: TestBatch
  hasInFlightRuns: boolean
  autoRefresh: boolean
  onAutoRefreshChange: (value: boolean) => void
  onSelectBatch: (batchId: string) => void
  onRefreshBatch: (batchId: string) => void
  busy: boolean
  recentBatches: BatchSummary[]
  recentBatchesLoading: boolean
  recentBatchesError?: string
  hasMoreRecentBatches: boolean
  onLoadMoreBatches: () => void
  batchCoverage: { passed: number; failed: number; unverified: number; pending: number; cancelled: number }
  trace?: BatchTrace
  traceError?: string
  diagnosticSummary: string
  conclusionBanner: ReactNode
  batchDiff?: BatchDiff
  batchDiffError?: string
  diffRows: DiffRow[]
  runFilter: RunFilter
  onRunFilterChange: (filter: RunFilter) => void
  visibleTraceRuns: TraceRun[]
  focusedRun?: TestRun
  focusedTrace?: TraceRun
  inspectorTab: string
  onInspectorTabChange: (tab: string) => void
  onlyAbnormalAssertions: boolean
  onOnlyAbnormalAssertionsChange: (value: boolean) => void
  environmentNames: Record<string, string>
  request: TestbotApiRequest
  traceVersion: number
  onFocusRun: (runId: string, tab?: 'assertions' | 'timeline' | 'logs' | 'artifacts') => void
  onCancelWorkflowBatch: (workflowId: string, batchId: string) => void
  onRerunWorkflowBatch: (workflowId: string, batchId: string, scope: 'all' | 'unsuccessful') => void
  canAdmin: boolean
  onOpenAdminOps: () => void
}) {
  const [historyOpen, setHistoryOpen] = useState(false)
  const [historyQuery, setHistoryQuery] = useState('')
  const matchingHistory = recentBatches.filter(item => {
    const query = historyQuery.trim().toLowerCase()
    return !query || item.id.toLowerCase().includes(query)
      || item.scripts.some(script => script.toLowerCase().includes(query))
  })
  const batchConclusion = (() => {
    if (!batch) return null
    const allCancelledOrPassed = batchCoverage.cancelled > 0
      && batchCoverage.passed + batchCoverage.cancelled === batch.runs.length
    const cancelling = batch.runs.some(run => run.status === 'test_cancelling')
    const tone = batch.all_passed ? 'passed'
      : cancelling || batch.runs.some(run => run.status === 'reconciling') ? 'warn'
        : batch.runs.some(run => !run.result) ? 'running'
          : allCancelledOrPassed ? 'neutral' : 'failed'
    const label = batch.all_passed ? '全部通过'
      : cancelling ? '取消中'
        : batch.runs.some(run => run.status === 'reconciling') ? '存在待核对运行'
          : batch.runs.some(run => !run.result) ? '等待结果'
            : allCancelledOrPassed ? '已取消' : '未全部通过'
    return { tone, label } as const
  })()

  // Merge trace runs and raw batch runs into a unified list so there is NEVER a duplicate table!
  const runItems = (() => {
    if (!batch) return []
    if (trace) {
      const byId = new Map(batch.runs.map(item => [item.id, item]))
      return visibleTraceRuns.map(tr => ({
        runId: tr.run_id,
        run: byId.get(tr.run_id),
        traceRun: tr,
      }))
    }
    return batch.runs.map(run => ({ runId: run.id, run, traceRun: undefined as TraceRun | undefined }))
  })()
  const visibleCases = [...(focusedRun?.result?.cases ?? [])]
    .filter(testCase => !onlyAbnormalAssertions || testCase.assertions.some(assertion => assertion.status !== 'passed'))
    .sort((a, b) => Number(a.result === 'passed') - Number(b.result === 'passed'))

  return <section className="tb-runs-view" aria-label="运行记录">
    {/* 1. Unified Batch Header & Coverage Ribbon */}
    <div className="tb-panel">
      <WorkbenchPanelHeader>
        <div className="tb-panel-title">
          <span>测试执行追踪</span>
          {batch && <>
            <Typography.Text code copyable={{ text: batch.id }} style={{ fontSize: 12 }}>
              {batch.id.slice(0, 12)}…
            </Typography.Text>
            {batchConclusion && (batchConclusion.tone === 'warn' || !conclusionBanner
              ? <StatusPill tone={batchConclusion.tone}>{batchConclusion.label}</StatusPill>
              : conclusionBanner)}
            {batch.workflow_id && <StatusPill tone="accent" dot={false}>工作流 r{batch.workflow_revision ?? trace?.workflow_revision ?? 1}</StatusPill>}
            {(batch.source ?? trace?.source)?.trigger === 'schedule' && <StatusPill tone="neutral" dot={false}>定时巡检</StatusPill>}
            {(batch.source ?? trace?.source)?.trigger === 'token' && <StatusPill tone="running" dot={false}>
              CI 令牌{(batch.source ?? trace?.source)?.reason ? ` · ${(batch.source ?? trace?.source)?.reason}` : ''}
            </StatusPill>}
          </>}
        </div>

        <Space size={8} wrap>
          {batch && hasInFlightRuns && <Tooltip title="存在执行中或等待结果的运行时每 2.5 秒自动同步">
            <Space size={4}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>实时同步</Typography.Text>
              <Switch size="small" aria-label="实时同步" checked={autoRefresh} onChange={onAutoRefreshChange} />
            </Space>
          </Tooltip>}
          {batch && <Button size="small" icon={<ReloadOutlined />} loading={busy} onClick={() => onRefreshBatch(batch.id)}>刷新</Button>}
          <Button size="small" icon={<HistoryOutlined />} onClick={() => setHistoryOpen(true)}>历史执行</Button>
        </Space>
      </WorkbenchPanelHeader>

      <Drawer title="历史执行" open={historyOpen} onClose={() => setHistoryOpen(false)} width="min(760px, 100vw)">
        <Input.Search
          allowClear
          placeholder="搜索已加载记录中的脚本或批次 ID"
          value={historyQuery}
          onChange={event => setHistoryQuery(event.target.value)}
          style={{ marginBottom: 12 }}
        />
        {recentBatchesError && <Alert type="error" showIcon message={recentBatchesError} style={{ marginBottom: 12 }} />}
        <ScrollTable<BatchSummary>
          rowKey="id"
          size="small"
          dataSource={matchingHistory}
          loading={recentBatchesLoading}
          pagination={false}
          locale={{ emptyText: <SimpleEmpty description="当前环境暂无执行记录" /> }}
          columns={[
            { title: '脚本', dataIndex: 'scripts', render: (scripts: string[]) => scripts.join('、') || '—' },
            { title: '批次 ID', dataIndex: 'id', render: (id: string) => <Typography.Text code copyable={{ text: id }}>{id.slice(0, 12)}</Typography.Text> },
            { title: '运行数', dataIndex: ['counts', 'runs'], width: 76 },
            { title: '结论', dataIndex: 'conclusion', width: 100 },
            { title: '时间', dataIndex: 'created_at', width: 130, render: (value: number) => formatRelativeTime(value) },
            { title: '', key: 'open', width: 82, render: (_: unknown, row: BatchSummary) =>
              <Button type="link" size="small" onClick={() => {
                setHistoryOpen(false)
                onSelectBatch(row.id)
              }}>查看执行</Button> },
          ]}
          footer={() => hasMoreRecentBatches ? <Button type="link" loading={recentBatchesLoading}
            onClick={onLoadMoreBatches}>加载更早记录</Button> : null}
        />
      </Drawer>

      {!batch ? (
        <div className="tb-panel-body" style={{ paddingBlock: 40 }}>
          <SimpleEmpty
            description={busy ? '正在读取批次…' : '在顶部查找历史批次或发起新批次'} />
        </div>
      ) : <>
        {/* Coverage Bar + Workflow Controls */}
        <div className="tb-panel-body" style={{ paddingBottom: 10 }}>
          {traceError && <Alert type="error" message={traceError} showIcon style={{ marginBottom: 10 }} />}
          <CoverageBar showLegend passed={batchCoverage.passed} failed={batchCoverage.failed}
            unverified={batchCoverage.unverified} pending={batchCoverage.pending} cancelled={batchCoverage.cancelled} />

          {((batch.source ?? trace?.source)?.ref || (batch.rerun_of ?? trace?.rerun_of) || batch.workflow_id) && (
            <Space size={6} wrap style={{ marginTop: 10 }}>
              {(batch.source ?? trace?.source)?.ref && <span className="tb-rev-chip">{(batch.source ?? trace?.source)?.ref}</span>}
              {(batch.source ?? trace?.source)?.commit_sha && <span className="tb-rev-chip">
                {(batch.source ?? trace?.source)?.commit_sha?.slice(0, 10)}
              </span>}
              {(batch.rerun_of ?? trace?.rerun_of) && <>
                <StatusPill tone="neutral" dot={false}>
                  {(batch.rerun_scope ?? trace?.rerun_scope) === 'unsuccessful' ? '重跑：仅未通过' : '重跑：全部'}
                </StatusPill>
                <Button type="link" size="small" style={{ paddingInline: 4 }}
                  onClick={() => onSelectBatch((batch.rerun_of ?? trace?.rerun_of)!)}>查看原批次</Button>
              </>}
              {batch.workflow_id && trace?.cancellable && <Button size="small" danger loading={busy}
                onClick={() => onCancelWorkflowBatch(batch.workflow_id!, batch.id)}>取消运行</Button>}
              {batch.workflow_id && batch.runs.every(run => run.status === 'finished' && run.result?.result !== 'cleanup_failed') && <>
                <Button size="small" loading={busy}
                  onClick={() => onRerunWorkflowBatch(batch.workflow_id!, batch.id, 'all')}>重跑全部</Button>
                {!batch.all_passed && <Button size="small" loading={busy}
                  onClick={() => onRerunWorkflowBatch(batch.workflow_id!, batch.id, 'unsuccessful')}>仅重跑未通过</Button>}
              </>}
            </Space>
          )}
        </div>

        {/* Filter & Telemetry Strip */}
        {trace && <div className="tb-filter-strip">
          <Space size={6} wrap>
            <button type="button" className={`tb-filter-chip${runFilter === 'all' ? ' is-active' : ''}`}
              aria-pressed={runFilter === 'all'}
              onClick={() => onRunFilterChange('all')}>
              全部运行 ({trace.summary.runs})
            </button>
            {trace.summary.passed > 0 && <button type="button" aria-pressed={runFilter === 'passed'}
              className={`tb-filter-chip${runFilter === 'passed' ? ' is-active' : ''}`}
              onClick={() => onRunFilterChange(runFilter === 'passed' ? 'all' : 'passed')}>
              仅看通过 ({trace.summary.passed})
            </button>}
            {(trace.summary.issue_runs ?? trace.summary.issues) > 0 && <button type="button" aria-pressed={runFilter === 'issues'}
              className={`tb-filter-chip is-danger${runFilter === 'issues' ? ' is-active' : ''}`}
              onClick={() => onRunFilterChange(runFilter === 'issues' ? 'all' : 'issues')}>
              待处理运行 ({trace.summary.issue_runs ?? trace.summary.issues})
            </button>}
            {trace.summary.reconciling > 0 && <button type="button" aria-pressed={runFilter === 'reconciling'}
              className={`tb-filter-chip${runFilter === 'reconciling' ? ' is-active' : ''}`}
              onClick={() => onRunFilterChange(runFilter === 'reconciling' ? 'all' : 'reconciling')}>
              待核对锁 ({trace.summary.reconciling})
            </button>}
          </Space>
          <Space size={12} style={{ fontSize: 12, color: '#64748b' }}>
            <span>尝试 <strong>{trace.summary.attempts}</strong></span>
            <span>Odoo RPC <strong>{trace.summary.rpc_calls}</strong>{trace.summary.rpc_errors > 0 ? ` (失败 ${trace.summary.rpc_errors})` : ''}</span>
            <Typography.Text type="secondary" copyable={{ text: trace.trace_id }} style={{ fontSize: 11.5 }}>
              Trace {trace.trace_id.slice(0, 10)}…
            </Typography.Text>
          </Space>
        </div>}
      </>}
    </div>

    {/* 2. Optional Workflow Regression Diff */}
    {batch?.workflow_id && batchDiffError && <Alert className="tb-run-comparison" type="error" showIcon
      message="回归对比读取失败" description={batchDiffError} />}
    {batch?.workflow_id && batchDiff && (batchDiff.baseline_batch_id ? <details key={batch.id} className="tb-run-comparison"
      open={batchDiff.new_failures.length > 0 || undefined}>
      <summary>回归对比 · {diffRows.length ? `${diffRows.length} 项` : '无差异'}</summary>
      <Typography.Text type="secondary" copyable={{ text: batchDiff.baseline_batch_id }}>
        基线 {batchDiff.baseline_batch_id}
      </Typography.Text>
      {diffRows.length > 0 && <ScrollTable size="small" scroll={{ x: 580 }} pagination={false} rowKey={item =>
            `${item.category}:${item.environment_id}:${item.kind}:${item.case_id ?? item.test_name}:${item.assertion_id ?? ''}`
          } dataSource={diffRows} columns={[
            {
              title: '分类', dataIndex: 'category', render: (value: string) => <StatusPill tone={
                value === '新增失败' ? 'failed' : value === '已修复' ? 'passed'
                  : value === '持续失败' ? 'failed' : 'warn'
              }>{value}</StatusPill>,
            },
            { title: '环境', dataIndex: 'environment_id' },
            {
              title: '用例 / 执行项', render: (_, item) => item.kind !== 'assertion'
                ? item.test_name : `${item.case_id} · ${item.assertion_id}`,
            },
            {
              title: '结果变化', render: (_, item) =>
                `${item.baseline_status ?? '无基线'} → ${item.current_status ?? '无结果'}`,
            },
          ]} />}
    </details> : <div className="tb-run-comparison">回归对比 · 暂无通过基线</div>)}

    {/* 3. Unified Master-Detail Trace Workbench (Zero Duplicate Tables!) */}
    {batch && <div className="tb-trace-workbench">
      {/* Left Rail: Clickable Run Cards */}
      <aside className="tb-run-rail" aria-label="环境运行列表">
        <div className="tb-ide-pane-head">
          <div className="tb-ide-pane-title">
            <span>环境运行列表</span>
            <Typography.Text type="secondary" style={{ fontSize: 11.5, fontWeight: 500 }}>({runItems.length})</Typography.Text>
          </div>
        </div>
        {runItems.length === 0 ? (
          <div style={{ padding: '36px 14px' }}>
            <SimpleEmpty description={runFilter === 'all' ? '当前批次暂无运行记录' : '当前筛选下没有匹配运行'}>
              {runFilter !== 'all' && <Button size="small" onClick={() => onRunFilterChange('all')}>显示全部运行</Button>}
            </SimpleEmpty>
          </div>
        ) : (
          <div className="tb-run-list">
            {runItems.map(({ runId, run, traceRun }) => {
              const isActive = runId === focusedRun?.id
              const envName = traceRun?.environment.name
                ?? (run ? (environmentNames[run.environment_id] ?? run.environment_id) : '—')
              const dbName = traceRun?.environment.physical_database ?? traceRun?.environment.database ?? run?.environment_id
              const status = traceRun?.result?.result ?? run?.result?.result ?? traceRun?.status ?? run?.status ?? 'pending'
              const hasResult = Boolean(traceRun?.result ?? run?.result)
              const executor = traceRun?.script.executor
              const scriptLabel = traceRun ? `${traceRun.script.id} · ${traceRun.script.revision}` : (run ? `${run.script_id} · ${run.revision}` : '—')

              return <div key={runId} className={`tb-run-card${isActive ? ' is-active' : ''}`}>
                <button type="button" className="tb-run-select" aria-pressed={isActive}
                  onClick={() => {
                    const defaultTab = hasResult
                      ? 'assertions'
                      : (status === 'test_running' || status === 'test_cancelling') ? 'logs' : 'timeline'
                    onFocusRun(runId, defaultTab)
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                    <Typography.Text strong style={{ fontSize: 13 }}>{envName}</Typography.Text>
                    <StatusPill tone={statusPillTone(status, hasResult)}>{testRunLabels[status] ?? status}</StatusPill>
                  </div>

                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    {executor && <span className="tb-exec-chip">{executorLabels[executor]?.label ?? executor}</span>}
                    {dbName && <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>{dbName}</Typography.Text>}
                  </div>

                  <Tooltip title={scriptLabel}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                      <span style={{ fontSize: 12, color: '#475569', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {scriptLabel}
                      </span>
                      <span className="tb-rev-chip">{runId.slice(0, 8)}</span>
                    </div>
                  </Tooltip>

                  {traceRun?.write_claim && (
                    <Tooltip title={`业务写入引用：${traceRun.write_claim.reference}`}>
                      <div>
                        <StatusPill tone={traceRun.write_claim.expired ? 'failed' : 'running'}>
                          写槽 {traceRun.write_claim.reference.slice(0, 14)}…
                        </StatusPill>
                      </div>
                    </Tooltip>
                  )}

                </button>
                {traceRun && traceRun.reports.length > 0 && (
                  <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', fontSize: 11.5 }}>
                    {traceRun.reports.map(item => (
                      <a key={item.id} href={'/api/artifacts/' + encodeURIComponent(item.id)} download
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 3, color: '#0f766e' }}>
                        <FileTextOutlined />{item.name}
                      </a>
                    ))}
                  </div>
                )}

                {traceRun && traceRun.issues.length > 0 && (
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                    {traceRun.issues.map((issue, idx) => (
                      <Tooltip key={idx} title={issueText(issue)}>
                        <button type="button"
                          className={`tb-issue-button is-${issue.kind === 'result_pending' ? 'neutral' : issue.kind === 'reconciliation_required' ? 'warn' : 'failed'}`}
                          onClick={() => onFocusRun(runId, issueInspectorTab(issue))}
                        >
                          {issueText(issue)}
                        </button>
                      </Tooltip>
                    ))}
                  </div>
                )}
              </div>
            })}
          </div>
        )}
      </aside>

      {/* Right Pane: Deep Run Inspector */}
      <div className="tb-run-detail">
        <div className="tb-ide-pane-head">
          <div className="tb-ide-pane-title">
            {focusedRun ? <>
              <span>{focusedRun.script_id} · {environmentNames[focusedRun.environment_id] ?? focusedRun.environment_id}</span>
              <StatusPill tone={statusPillTone(focusedRun.result?.result ?? focusedRun.status, Boolean(focusedRun.result))}>
                {testRunLabels[focusedRun.result?.result ?? focusedRun.status] ?? (focusedRun.result?.result ?? focusedRun.status)}
              </StatusPill>
            </> : <span>运行详情检视</span>}
          </div>
        </div>

        <div className="tb-run-detail-body">
          {!focusedRun ? (
            <SimpleEmpty description="选择左侧运行查看断言对比、统一时间线、实时日志与归档制品" />
          ) : <>
            {focusedRun.status === 'reconciling' && <Alert type="warning" showIcon style={{ marginBottom: 14 }}
              message="目标数据库存在未决写入，当前运行处于待核对状态"
              description={`业务引用 ${focusedTrace?.write_claim?.reference ?? '—'} 仍占用物理库 ${focusedTrace?.write_claim?.physical_database ?? '—'}，确认远端单据并清理后方可归档。`}
              action={canAdmin && <Button size="small" type="primary" onClick={onOpenAdminOps}>在线对账解封</Button>} />}

            {focusedRun.result?.diagnostic && <Alert type="error" showIcon style={{ marginBottom: 14 }}
              message="执行诊断信息" description={focusedRun.result.diagnostic} />}

            {focusedRun.result && (!focusedRun.result.cleanup_ok || !focusedRun.result.reports_archived) &&
              <Alert type="warning" showIcon message={[
                !focusedRun.result.cleanup_ok && '环境清理未确认',
                !focusedRun.result.reports_archived && '报告待归档',
              ].filter(Boolean).join(' · ')} />}
            <details key={focusedRun.id} className="tb-form-details">
              <summary>运行信息</summary>
              <Space wrap>
                <Typography.Text copyable={{ text: focusedRun.id }}>运行 ID {focusedRun.id}</Typography.Text>
                {(focusedRun.script_digest || focusedTrace?.script.sha256) && <Typography.Text
                  copyable={{ text: focusedRun.script_digest || focusedTrace?.script.sha256 }}>
                  SHA-256 {(focusedRun.script_digest || focusedTrace?.script.sha256)?.slice(0, 12)}…
                </Typography.Text>}
                {trace && <Tooltip title="复制 JSON 排障摘要到剪贴板">
                  <Typography.Text copyable={{ text: diagnosticSummary, icon: [<CopyOutlined key="c" />, <CopyOutlined key="d" />] }}
                    style={{ fontSize: 12, color: '#475569' }}>
                    排障摘要
                  </Typography.Text>
                </Tooltip>}
              </Space>
              <div className="tb-meta-grid">
                <div className="tb-meta-cell">
                  <span className="tb-meta-label">冻结脚本</span>
                  <Tooltip title={`${focusedRun.script_id} @ ${focusedRun.revision}`}>
                    <span className="tb-meta-val">{focusedRun.script_id} @ {focusedRun.revision}</span>
                  </Tooltip>
                </div>
                <div className="tb-meta-cell">
                  <span className="tb-meta-label">执行器</span>
                  <span className="tb-meta-val">
                    {focusedTrace ? (executorLabels[focusedTrace.script.executor]?.label ?? focusedTrace.script.executor) : '—'}
                  </span>
                </div>
                <div className="tb-meta-cell">
                  <span className="tb-meta-label">环境清理</span>
                  <span className="tb-meta-val">
                    {focusedRun.result
                      ? (focusedRun.result.cleanup_ok ? <StatusPill tone="passed">已确认</StatusPill> : <StatusPill tone="failed">未确认</StatusPill>)
                      : <StatusPill tone="neutral">待结束</StatusPill>}
                  </span>
                </div>
                <div className="tb-meta-cell">
                  <span className="tb-meta-label">报告归档</span>
                  <span className="tb-meta-val">
                    {focusedRun.result
                      ? (focusedRun.result.reports_archived ? <StatusPill tone="passed">已归档</StatusPill> : <StatusPill tone="warn">待归档</StatusPill>)
                      : <StatusPill tone="neutral">待归档</StatusPill>}
                  </span>
                </div>
              </div>
            </details>

            {focusedTrace && focusedTrace.attempts.length > 0 && (
              <div style={{ marginBottom: 12 }}>
                <div className="tb-spec-label">执行尝试记录 ({focusedTrace.attempts.length})</div>
                <ScrollTable rowKey="attempt_id" size="small" pagination={false}
                  dataSource={focusedTrace.attempts} columns={[
                    { title: '尝试', render: (_, a) => <span className="tb-rev-chip">{a.attempt_id.slice(0, 10)}</span> },
                    { title: '类型', dataIndex: 'kind', render: k => k === 'runner' ? 'Runner 领取' : k === 'write' ? '写入执行' : '—' },
                    { title: 'Runner', dataIndex: 'runner', render: r => r ?? '—' },
                    { title: '结果', render: (_, a) => `${attemptOutcomeLabels[a.outcome] ?? a.outcome}${a.reason ? ' · ' + a.reason : ''}` },
                    { title: '耗时', dataIndex: 'duration_ms', render: v => v === null ? '—' : `${v} ms` },
                    {
                      title: 'Odoo RPC', render: (_, a) => a.rpc.calls
                        ? `${a.rpc.calls} 次 · ${a.rpc.total_ms} ms` : '—',
                    },
                  ]} />
              </div>
            )}
            <Tabs size="small" activeKey={inspectorTab} onChange={onInspectorTabChange} items={[
              {
                key: 'assertions',
                label: `用例与单测 (${focusedRun.result?.pytest_tests?.length ?? (focusedRun.result?.cases.length ?? 0)})`,
                children: focusedRun.result?.pytest_tests?.length ? <ScrollTable size="small"
                  dataSource={focusedRun.result.pytest_tests.map((item, index) => ({ ...item, key: index })).sort(nonPassingFirst)}
                  pagination={{ pageSize: 15, hideOnSinglePage: true }}
                  columns={[
                    { title: '测试项', dataIndex: 'name', render: name => <Typography.Text code>{name}</Typography.Text> },
                    { title: '诊断', dataIndex: 'diagnostic', render: diagnostic => diagnostic || '—' },
                    {
                      title: '判定', dataIndex: 'status', width: 92, render: status =>
                        <StatusPill tone={status === 'passed' ? 'passed' : status === 'skipped' ? 'warn' : 'failed'}>
                          {testResultLabels[status] ?? status}
                        </StatusPill>,
                    },
                  ]} /> : !focusedRun.result?.cases.length
                  ? <Typography.Text type="secondary">当前运行尚无用例级断言结果，请切换至「实时日志」或「统一时间线与 RPC」查看进展。</Typography.Text>
                  : <>
                    <Space style={{ marginBottom: 10 }}>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>仅看失败与缺证据断言</Typography.Text>
                      <Switch size="small" checked={onlyAbnormalAssertions} onChange={onOnlyAbnormalAssertionsChange} />
                    </Space>
                    {visibleCases.length === 0 ? <Typography.Text type="secondary">
                      当前运行没有失败或缺证据断言。
                    </Typography.Text> : <Space direction="vertical" size={10} style={{ width: '100%' }}>
                      {visibleCases.map(testCase => {
                        const assertions = [...testCase.assertions].sort(nonPassingFirst)
                        return <Card key={testCase.id} size="small"
                          title={<Space size={6}>
                            <Typography.Text strong>{testCase.id}</Typography.Text>
                            <span className="tb-rev-chip">r{testCase.revision}</span>
                          </Space>}
                          extra={<StatusPill tone={testCase.result === 'passed' ? 'passed' : testCase.result === 'business_failure' ? 'failed' : 'warn'}>
                            {testResultLabels[testCase.result] ?? testCase.result}
                          </StatusPill>}>
                          <ScrollTable rowKey="id" size="small" pagination={false} scroll={{ x: 760 }}
                            dataSource={assertions} columns={[
                            { title: '断言', dataIndex: 'id', render: id => <Typography.Text code style={{ whiteSpace: 'nowrap' }}>{id}</Typography.Text> },
                            { title: '预期值', dataIndex: 'expected', render: v => <pre className="tb-code-box">{displayTestValue(v)}</pre> },
                            { title: '实际值', render: (_, a) => <pre className="tb-code-box">{a.evidence ? displayTestValue(a.actual) : '—'}</pre> },
                            {
                              title: '验证证据', render: (_, a) => a.evidence
                                ? <StatusPill tone="accent" dot={false}>{a.evidence.source} · {a.evidence.reference}</StatusPill>
                                : <StatusPill tone="warn">缺少证据</StatusPill>,
                            },
                            {
                              title: '判定', dataIndex: 'status', render: s =>
                                <StatusPill tone={s === 'passed' ? 'passed' : s === 'failed' ? 'failed' : 'warn'}>
                                  {testResultLabels[s] ?? s}
                                </StatusPill>,
                            },
                          ]} />
                        </Card>
                      })}
                    </Space>}
                  </>,
              },
              {
                key: 'timeline',
                label: '统一时间线与 RPC',
                children: <>
                  <RunTimeline key={focusedRun.id} runId={focusedRun.id} request={request} version={traceVersion} />
                </>,
              },
              {
                key: 'logs',
                label: '实时日志',
                children: <RunLiveLogs key={focusedRun.id} runId={focusedRun.id} status={focusedRun.status} request={request} />,
              },
              {
                key: 'artifacts',
                label: '报告与制品',
                children: <RunArtifacts key={focusedRun.id} runId={focusedRun.id} request={request} />,
              },
            ]} />
          </>}
        </div>
      </div>
    </div>}
  </section>
}
