import { OperationsStrip } from './platform-ui'
import { useEffect, useMemo, useRef, useState } from 'react'
import { App, Button, Drawer, Select, Space, Typography } from 'antd'
import {
  CheckCircleOutlined, ClockCircleOutlined, ExperimentOutlined, FileTextOutlined,
  FolderOpenOutlined, LockOutlined, PlayCircleOutlined, PlusOutlined, SafetyCertificateOutlined,
  SettingOutlined, SyncOutlined, ThunderboltOutlined, WarningOutlined,
} from '@ant-design/icons'
import type { TestbotApiRequest } from './run-artifacts'
import { TestRepositories } from './test-repositories'
import { TestbotAdminDrawer } from './testbot/admin-ops'
import { CaseLibraryView } from './testbot/case-library'
import { StandardCaseLibrary } from './testbot/standard-library'
import { TestbotOverview } from './testbot/overview'
import { BatchComposer } from './testbot/run-panels'
import { TestbotRunsView } from './testbot/runs-view'
import {
  CoverageBar, StatusPill, formatRelativeTime,
  type BatchDiff, type BatchSummary, type BatchTrace, type Environment, type RunFilter,
  type Session, type TestBatch, type TestCase, type TestTarget, type TestbotHealthSummary, type ViewKey,
} from './testbot/types'
import './testbot.css'

export type { TestbotApiRequest }

const batchLimit = 32
const recentBatchPageSize = 20

export function Testbot({ session, environments, request }: {
  session: Session
  environments: Environment[]
  request: TestbotApiRequest
}) {
  const { message } = App.useApp()
  const [view, setView] = useState<ViewKey>(() => {
    const params = new URLSearchParams(window.location.search)
    if (params.get('batch')) return 'runs'
    const tab = params.get('tab')
    if (tab === 'cases' || tab === 'library') return 'cases'
    if (tab === 'standard-library') return 'standard-library'
    if (tab === 'scripts') return 'cases'
    if (tab === 'workflows' || tab === 'repositories') return 'workflows'
    if (tab === 'runs') return 'runs'
    return 'overview'
  })
  const [createScriptForCase, setCreateScriptForCase] = useState<string>()
  const [scriptsDrawerOpen, setScriptsDrawerOpen] = useState(false)
  const [scriptIdsFilter, setScriptIdsFilter] = useState<string[]>()
  const [openScriptTarget, setOpenScriptTarget] = useState<{
    repository_id: string; path: string; revision: number
  }>()
  const [allRecentBatches, setAllRecentBatches] = useState<BatchSummary[]>([])
  const [batch, setBatch] = useState<TestBatch>()
  const [trace, setTrace] = useState<BatchTrace>()
  const [traceError, setTraceError] = useState<string>()
  const [batchDiff, setBatchDiff] = useState<BatchDiff>()
  const [batchDiffError, setBatchDiffError] = useState<string>()
  const [focusedRunId, setFocusedRunId] = useState<string>()
  const [runFilter, setRunFilter] = useState<RunFilter>('all')
  const [onlyAbnormalAssertions, setOnlyAbnormalAssertions] = useState(false)
  const [inspectorTab, setInspectorTab] = useState('assertions')
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<{ targets: TestTarget[]; request_id: string }>()
  const [traceVersion, setTraceVersion] = useState(0)
  const [stagedTargets, setStagedTargets] = useState<TestTarget[]>([])

  // Case library shared state for Dashboard KPI & Module Coverage drill-down
  const [activeEnvironmentId, setActiveEnvironmentId] = useState<string | undefined>(() => environments[0]?.id)
  const [cases, setCases] = useState<TestCase[]>([])
  const [casesBusy, setCasesBusy] = useState(false)
  const [casesError, setCasesError] = useState<string>()
  const casesRequestId = useRef(0)
  const [recentBatchesLoading, setRecentBatchesLoading] = useState(false)
  const [hasMoreRecentBatches, setHasMoreRecentBatches] = useState(false)
  const [recentBatchesError, setRecentBatchesError] = useState<string>()
  const recentBatchesRequestId = useRef(0)
  const [libraryModule, setLibraryModule] = useState('ALL')
  const [libraryFilter, setLibraryFilter] = useState<'all' | 'ready' | 'needs_expectations'>('all')
  const [batchLookup, setBatchLookup] = useState('')
  const [opsTab, setOpsTab] = useState<'roles-db' | 'reconciliations'>()
  const [launcherOpen, setLauncherOpen] = useState(false)
  const [adminHealth, setAdminHealth] = useState<TestbotHealthSummary>()

  useEffect(() => {
    const controller = new AbortController()
    request<TestbotHealthSummary>('/admin/testbot/health', { signal: controller.signal })
      .then(res => { if (!controller.signal.aborted) setAdminHealth(res) })
      .catch(() => { /* Non-admin users receive 403; keep UI clean */ })
    return () => controller.abort()
  }, [request, traceVersion])

  const activeEnvironment = environments.find(item => item.id === activeEnvironmentId)
  const scopedEnvironments = activeEnvironment ? [activeEnvironment] : []
  const recentBatches = useMemo(
    () => activeEnvironmentId
      ? allRecentBatches.filter(item => item.environments.includes(activeEnvironmentId))
      : [],
    [activeEnvironmentId, allRecentBatches],
  )
  const lookup = batchLookup.trim().toLowerCase()
  const batchOptions = recentBatches.filter(item =>
    !lookup || item.id.toLowerCase().includes(lookup) || item.scripts.some(script => script.toLowerCase().includes(lookup)),
  ).map(item => ({
    value: item.id,
    label: `${item.scripts.join('、')} · ${item.id.slice(0, 8)} · ${formatRelativeTime(item.created_at)}`,
  }))
  if (/^[a-f0-9]{32}$/.test(lookup) && batchOptions.length === 0) {
    batchOptions.push({ value: lookup, label: `按批次 ID 打开 ${lookup}` })
  }

  const environmentNames = useMemo(
    () => Object.fromEntries(environments.map(item => [item.id, item.name])),
    [environments],
  )

  useEffect(() => {
    if (!activeEnvironment && environments[0]) setActiveEnvironmentId(environments[0].id)
  }, [activeEnvironment, environments])

  function updateBatchUrl(batchId?: string) {
    const url = new URL(window.location.href)
    if (batchId) url.searchParams.set('batch', batchId)
    else url.searchParams.delete('batch')
    window.history.replaceState(window.history.state, '', url)
  }

  function switchEnvironment(id: string, silent = false) {
    if (id === activeEnvironmentId) return
    updateBatchUrl()
    setActiveEnvironmentId(id)
    casesRequestId.current += 1
    recentBatchesRequestId.current += 1
    setCases([])
    setBatch(undefined)
    setTrace(undefined)
    setTraceError(undefined)
    setBatchDiff(undefined)
    setBatchDiffError(undefined)
    setFocusedRunId(undefined)
    setStagedTargets([])
    setPending(undefined)
    setBatchLookup('')
    setRunFilter('all')
    setView('overview')
    if (!silent) void message.info(`已切换到${environmentNames[id] ?? id}，当前工作区已隔离`)
  }

  async function loadCases(id: string, file?: File) {
    const path = '/environments/' + encodeURIComponent(id) + '/test-cases'
    const requestId = ++casesRequestId.current
    setCasesBusy(true)
    setCasesError(undefined)
    try {
      if (file) {
        await request(path + '/import', {
          method: 'POST', body: file, headers: { 'X-CSRF-Token': session.csrf_token },
        })
        void message.success('用例工作簿已导入并生成新修订')
      }
      const rows = await request<TestCase[]>(path)
      if (requestId === casesRequestId.current) setCases(rows)
    } catch (err) {
      if (requestId === casesRequestId.current) setCasesError((err as Error).message)
    } finally {
      if (requestId === casesRequestId.current) setCasesBusy(false)
    }
  }

  useEffect(() => {
    if (activeEnvironmentId) {
      setCases([])
      void loadCases(activeEnvironmentId)
    }
  }, [activeEnvironmentId])

  async function refreshRecentBatches(environmentId = activeEnvironmentId) {
    const requestId = ++recentBatchesRequestId.current
    setRecentBatchesLoading(true)
    setRecentBatchesError(undefined)
    try {
      const query = new URLSearchParams({ limit: String(recentBatchPageSize + 1) })
      if (environmentId) query.set('environment_id', environmentId)
      const items = await request<BatchSummary[]>(`/test-batches?${query}`)
      if (requestId === recentBatchesRequestId.current) {
        setAllRecentBatches(items.slice(0, recentBatchPageSize))
        setHasMoreRecentBatches(items.length > recentBatchPageSize)
      }
    } catch (cause) {
      if (requestId === recentBatchesRequestId.current) setRecentBatchesError((cause as Error).message)
    } finally {
      if (requestId === recentBatchesRequestId.current) setRecentBatchesLoading(false)
    }
  }

  useEffect(() => {
    setAllRecentBatches([])
    setHasMoreRecentBatches(false)
    if (activeEnvironmentId) void refreshRecentBatches(activeEnvironmentId)
  }, [activeEnvironmentId])

  async function loadMoreRecentBatches() {
    if (!activeEnvironmentId || !hasMoreRecentBatches || recentBatchesLoading) return
    const offset = allRecentBatches.length
    const requestId = ++recentBatchesRequestId.current
    setRecentBatchesLoading(true)
    setRecentBatchesError(undefined)
    try {
      const query = new URLSearchParams({
        limit: String(recentBatchPageSize + 1), offset: String(offset), environment_id: activeEnvironmentId,
      })
      const items = await request<BatchSummary[]>(`/test-batches?${query}`)
      if (requestId === recentBatchesRequestId.current) {
        setAllRecentBatches(current => [...current, ...items.slice(0, recentBatchPageSize)])
        setHasMoreRecentBatches(items.length > recentBatchPageSize)
      }
    } catch (cause) {
      if (requestId === recentBatchesRequestId.current) setRecentBatchesError((cause as Error).message)
    } finally {
      if (requestId === recentBatchesRequestId.current) setRecentBatchesLoading(false)
    }
  }

  useEffect(() => {
    const batchId = new URLSearchParams(window.location.search).get('batch')
    if (!batchId) return
    const controller = new AbortController()
    void find(batchId, 'all', controller.signal)
    return () => controller.abort()
  }, [])

  // Load trace whenever batch or traceVersion updates
  useEffect(() => {
    if (!batch) {
      setTrace(undefined)
      return
    }
    const controller = new AbortController()
    if (trace?.batch_id !== batch.id) setTrace(undefined)
    setTraceError(undefined)
    request<BatchTrace>('/test-batches/' + encodeURIComponent(batch.id) + '/trace', { signal: controller.signal })
      .then(result => {
        if (!controller.signal.aborted) {
          setTrace(result)
          setTraceError(undefined)
          setFocusedRunId(current => {
            if (current && batch.runs.some(item => item.id === current)) return current
            const firstAtRisk = result.runs.find(item => item.issues.length > 0)?.run_id
            return firstAtRisk ?? batch.runs[0]?.id
          })
        }
      })
      .catch((cause: Error) => { if (!controller.signal.aborted) setTraceError(cause.message) })
    return () => controller.abort()
  }, [batch, request, traceVersion])

  useEffect(() => {
    if (!batch?.workflow_id) {
      setBatchDiff(undefined)
      setBatchDiffError(undefined)
      return
    }
    const controller = new AbortController()
    if (batchDiff?.batch_id !== batch.id) setBatchDiff(undefined)
    setBatchDiffError(undefined)
    request<BatchDiff>(`/test-batches/${encodeURIComponent(batch.id)}/diff`, { signal: controller.signal })
      .then(result => {
        if (!controller.signal.aborted) {
          setBatchDiff(result)
          setBatchDiffError(undefined)
        }
      })
      .catch((cause: Error) => {
        if (!controller.signal.aborted) {
          setBatchDiff(undefined)
          setBatchDiffError(cause.message)
        }
      })
    return () => controller.abort()
  }, [batch, request, traceVersion])

  // Live streaming poll when current batch still has in-flight runs
  const hasInFlightRuns = Boolean(batch?.runs.some(
    run => ['test_staged', 'test_queued', 'test_running', 'test_cancelling', 'awaiting_results'].includes(run.status),
  ))
  const pollingBatchId = batch?.id
  useEffect(() => {
    if (!pollingBatchId || !hasInFlightRuns || !autoRefresh) return
    const controller = new AbortController()
    let polling = false
    const timer = window.setInterval(() => {
      if (polling) return
      polling = true
      request<TestBatch>('/test-batches/' + encodeURIComponent(pollingBatchId), { signal: controller.signal })
        .then(next => {
          if (controller.signal.aborted) return
          setBatch(next)
          setTraceVersion(val => val + 1)
          void refreshRecentBatches()
        })
        .catch(() => undefined)
        .finally(() => { polling = false })
    }, 2500)
    return () => { controller.abort(); window.clearInterval(timer) }
  }, [autoRefresh, hasInFlightRuns, pollingBatchId, request])

  async function start(targets: TestTarget[]) {
    if (!activeEnvironmentId || targets.some(target => target.environment_id !== activeEnvironmentId)) {
      void message.error('本次提交只能包含当前工作环境的测试目标。')
      return
    }
    const payload = pending && JSON.stringify(pending.targets) === JSON.stringify(targets)
      ? pending : { targets, request_id: crypto.randomUUID() }
    setPending(payload)
    setBusy(true)
    try {
      const created = await request<TestBatch>('/test-batches', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify(payload),
      })
      updateBatchUrl(created.id)
      setBatch(created)
      setFocusedRunId(created.runs[0]?.id)
      setRunFilter('all')
      setPending(undefined)
      setStagedTargets([])
      setLauncherOpen(false)
      setTraceVersion(val => val + 1)
      setView('runs')
      void refreshRecentBatches()
    } catch (error) {
      void message.error((error as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function find(id: string, filter: RunFilter = 'all', deepLink?: AbortSignal) {
    const trimmed = id.trim()
    if (!trimmed || (busy && !deepLink)) return
    setBusy(true)
    try {
      const loaded = await request<TestBatch>('/test-batches/' + encodeURIComponent(trimmed), { signal: deepLink })
      if (deepLink?.aborted) return
      if (activeEnvironmentId && loaded.runs.length > 0 && !loaded.runs.some(run => run.environment_id === activeEnvironmentId)) {
        const matchingEnvironment = deepLink && environments.find(env => loaded.runs.some(run => run.environment_id === env.id))
        if (!matchingEnvironment) {
          throw new Error(`此批次不属于当前环境「${environmentNames[activeEnvironmentId] ?? activeEnvironmentId}」，请切换工作环境后重试。`)
        }
        switchEnvironment(matchingEnvironment.id, true)
      }
      if (loaded.id !== batch?.id) {
        setTrace(undefined)
        setTraceError(undefined)
        setBatchDiff(undefined)
        setFocusedRunId(undefined)
      }
      updateBatchUrl(loaded.id)
      setBatch(loaded)
      setRunFilter(filter)
      setTraceVersion(val => val + 1)
      setView('runs')
    } catch (error) {
      if (!deepLink?.aborted) void message.error((error as Error).message)
    } finally {
      if (!deepLink?.aborted) setBusy(false)
    }
  }

  function openRuns(filter: RunFilter = 'all') {
    setView('runs')
    setRunFilter(filter)
    if (batch || busy) return
    const recent = filter === 'issues'
      ? recentBatches.find(item => item.conclusion === 'not_passed' || item.conclusion === 'reconciling')
      : recentBatches[0]
    if (recent) void find(recent.id, filter)
  }

  function focusRun(runId: string, tab?: 'assertions' | 'timeline' | 'logs' | 'artifacts') {
    if (focusedRunId !== runId) setOnlyAbnormalAssertions(false)
    setFocusedRunId(runId)
    if (tab) setInspectorTab(tab)
    setView('runs')
  }

  const [pendingRerun, setPendingRerun] = useState<{ key: string; request_id: string }>()

  async function cancelWorkflowBatch(workflowId: string, batchId: string) {
    setBusy(true)
    try {
      const updated = await request<TestBatch>(
        `/test-workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(batchId)}/cancel`,
        { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token }, body: '{}' },
      )
      setBatch(updated)
      setTraceVersion(val => val + 1)
      void refreshRecentBatches()
    } catch (error) {
      void message.error((error as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function rerunWorkflowBatch(workflowId: string, batchId: string, scope: 'all' | 'unsuccessful') {
    const key = `${workflowId}:${batchId}:${scope}`
    const request_id = pendingRerun?.key === key ? pendingRerun.request_id : crypto.randomUUID()
    setPendingRerun({ key, request_id })
    setBusy(true)
    try {
      const created = await request<TestBatch>(
        `/test-workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(batchId)}/rerun`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
          body: JSON.stringify({ request_id, scope }),
        },
      )
      setPendingRerun(undefined)
      updateBatchUrl(created.id)
      setBatch(created)
      setFocusedRunId(created.runs[0]?.id)
      setRunFilter('all')
      setTraceVersion(val => val + 1)
      void refreshRecentBatches()
    } catch (error) {
      void message.error((error as Error).message)
    } finally {
      setBusy(false)
    }
  }

  // Aggregate KPI metrics from recent batches & active case library
  const aggregateRuns = useMemo(() => recentBatches.reduce((acc, item) => ({
    runs: acc.runs + item.counts.runs,
    passed: acc.passed + item.counts.passed,
    failed: acc.failed + item.counts.failed,
    unverified: acc.unverified + item.counts.unverified,
    pending: acc.pending + item.counts.pending,
    cancelled: acc.cancelled + item.counts.cancelled,
    reconciling: acc.reconciling + item.counts.reconciling,
  }), { runs: 0, passed: 0, failed: 0, unverified: 0, pending: 0, reconciling: 0, cancelled: 0 }), [recentBatches])

  const readyCasesCount = useMemo(() => cases.filter(item => item.status === 'ready').length, [cases])
  const pendingBatches = recentBatches.filter(item => item.counts.pending > 0)
  const issueBatches = recentBatches.filter(item => item.counts.failed + item.counts.unverified + item.counts.reconciling > 0)
  const moduleSummary = useMemo(() => {
    const map = new Map<string, { module: string; total: number; ready: number }>()
    for (const item of cases) {
      if (item.deleted || !item.module) continue
      const entry = map.get(item.module) ?? { module: item.module, total: 0, ready: 0 }
      entry.total += 1
      if (item.status === 'ready') entry.ready += 1
      map.set(item.module, entry)
    }
    return Array.from(map.values()).sort((a, b) =>
      (b.total - b.ready) - (a.total - a.ready) || a.module.localeCompare(b.module))
  }, [cases])

  const passRateText = aggregateRuns.runs > 0
    ? `${Math.round((aggregateRuns.passed / aggregateRuns.runs) * 100)}%`
    : '—'
  const caseCoverageText = cases.length > 0
    ? `${Math.round((readyCasesCount / cases.length) * 100)}%`
    : '—'

  // Current batch derived maps & coverage
  const traceByRun = useMemo(
    () => new Map((trace?.runs ?? []).map(item => [item.run_id, item])),
    [trace],
  )
  const batchCoverage = useMemo(() => {
    if (!batch) return { passed: 0, failed: 0, unverified: 0, pending: 0, cancelled: 0 }
    let passed = 0, failed = 0, unverified = 0, pending = 0, cancelled = 0
    for (const run of batch.runs) {
      if (run.status === 'reconciling' || !run.result) pending += 1
      else if (run.result.result === 'passed') passed += 1
      else if (run.result.result === 'unverified') unverified += 1
      else if (run.result.result === 'cancelled') cancelled += 1
      else failed += 1
    }
    return { passed, failed, unverified, pending, cancelled }
  }, [batch])

  const visibleTraceRuns = useMemo(() => {
    const all = trace?.runs ?? []
    if (runFilter === 'issues') return all.filter(r => r.issues.length > 0)
    if (runFilter === 'passed') return all.filter(r => r.result?.result === 'passed' && r.issues.length === 0)
    if (runFilter === 'reconciling') return all.filter(r => r.status === 'reconciling' || Boolean(r.write_claim))
    return all
  }, [runFilter, trace])

  const focusedRun = useMemo(
    () => {
      const selected = batch?.runs.find(item => item.id === focusedRunId)
      if (!trace || runFilter === 'all') return selected ?? batch?.runs[0]
      if (selected && visibleTraceRuns.some(item => item.run_id === selected.id)) return selected
      return batch?.runs.find(item => item.id === visibleTraceRuns[0]?.run_id)
    },
    [batch, focusedRunId, runFilter, trace, visibleTraceRuns],
  )
  const focusedTrace = focusedRun ? traceByRun.get(focusedRun.id) : undefined
  const diagnosticSummary = useMemo(() => {
    if (!batch || !focusedRun) return ''
    const result = focusedRun.result
    return JSON.stringify({
      batch_id: batch.id,
      run_id: focusedRun.id,
      trace_id: trace?.trace_id ?? batch.id,
      status: focusedRun.status,
      result: result?.result ?? null,
      script: {
        id: focusedRun.script_id,
        revision: focusedRun.revision,
        sha256: focusedRun.script_digest ?? null,
        executor: focusedTrace?.script.executor ?? null,
      },
      failed_assertions: (result?.cases ?? []).flatMap(testCase => testCase.assertions
        .filter(assertion => assertion.status !== 'passed')
        .map(assertion => ({ case_id: testCase.id, assertion_id: assertion.id, status: assertion.status }))),
      failed_pytest: (result?.pytest_tests ?? []).filter(test => test.status !== 'passed')
        .map(test => ({ name: test.name, status: test.status })),
      issue_kinds: (focusedTrace?.issues ?? []).map(issue => issue.kind),
    }, null, 2)
  }, [batch, focusedRun, focusedTrace, trace?.trace_id])
  const conclusionBanner = trace && ({
    passed: <StatusPill tone="passed" dot={false}><CheckCircleOutlined style={{ marginRight: 4 }} />全部通过且证据完整</StatusPill>,
    pending: <StatusPill tone="warn" dot={false}><ClockCircleOutlined style={{ marginRight: 4 }} />仍有运行未完成或待核对</StatusPill>,
    not_passed: <StatusPill tone="failed" dot={false}><WarningOutlined style={{ marginRight: 4 }} />未通过或证据不完整</StatusPill>,
    cancelled: <StatusPill tone="neutral" dot={false}>已取消</StatusPill>,
  })[trace.conclusion]

  const diffRows = batchDiff ? ([
    ...batchDiff.new_failures.map(item => ({ ...item, category: '新增失败' })),
    ...batchDiff.fixed.map(item => ({ ...item, category: '已修复' })),
    ...batchDiff.still_failing.map(item => ({ ...item, category: '持续失败' })),
    ...batchDiff.unverified.map(item => ({ ...item, category: '缺少证据' })),
  ]) : []

  return <>
    <div className="tb-page">
    <header className="tb-module-header">
      <div className="tb-environment-scope" style={{ paddingRight: 10, borderRight: '1px solid var(--tb-border)' }}>
        <LockOutlined className="tb-env-icon" aria-hidden />
        <Select size="small" showSearch optionFilterProp="label" aria-label="TestBot 当前工作环境"
          value={activeEnvironmentId} disabled={!environments.length || busy}
          placeholder="选择环境" options={environments.map(item => ({ value: item.id, label: item.name }))}
          onChange={id => switchEnvironment(id)} />
      </div>
      <nav className="tb-side-nav" aria-label="Testbot 导航">
        {([
          ['overview', '总览', <SafetyCertificateOutlined aria-hidden />, undefined],
          ['cases', '业务用例', <FileTextOutlined aria-hidden />, cases.length > 0 ? cases.length : undefined],
          ['workflows', 'CI 工作流', <ThunderboltOutlined aria-hidden />, undefined],
          ['runs', '运行记录', <PlayCircleOutlined aria-hidden />, recentBatches.length > 0 ? recentBatches.length : undefined],
          ['standard-library', '标准用例库', <FolderOpenOutlined aria-hidden />, undefined],
        ] as const).map(([key, label, icon, count]) => <button key={key} type="button" aria-current={view === key ? 'page' : undefined}
          className={view === key ? 'is-active' : ''} onClick={() => key === 'runs' ? openRuns() : setView(key)}>
          {icon}<span>{label}</span>
          {count !== undefined && <span className="tb-nav-count">{count}</span>}
          {key === 'runs' && recentBatches.some(item => item.conclusion === 'pending' || item.conclusion === 'reconciling') && <i />}
        </button>)}
      </nav>
      <div className="tb-header-actions">
        <Select className="tb-quick-lookup" size="small" showSearch aria-label="查找批次"
          placeholder="搜索脚本或批次 ID" filterOption={false} searchValue={batchLookup}
          options={batchOptions} popupMatchSelectWidth={304} loading={recentBatchesLoading} disabled={!activeEnvironmentId || busy}
          popupRender={menu => <>
            {menu}
            {hasMoreRecentBatches && <div style={{ padding: '6px 10px', borderTop: '1px solid var(--tb-border)' }}>
              <Button type="link" size="small" loading={recentBatchesLoading} onMouseDown={event => event.preventDefault()}
                onClick={() => void loadMoreRecentBatches()}>加载更早记录</Button>
            </div>}
          </>}
          notFoundContent={lookup ? '没有匹配的近期批次' : '当前环境暂无近期批次'}
          onSearch={setBatchLookup} onBlur={() => setBatchLookup('')}
          onSelect={id => { setBatchLookup(''); void find(id) }} />
        {adminHealth && activeEnvironmentId && <Button size="small" icon={<SettingOutlined aria-hidden />}
          onClick={() => setOpsTab('roles-db')}>
          运维{adminHealth.reconciling_runs > 0 ? ` (${adminHealth.reconciling_runs})` : ''}
        </Button>}
        <Button size="small" type="primary" icon={<PlusOutlined aria-hidden />} onClick={() => setLauncherOpen(true)}
          disabled={!activeEnvironment || busy}>
          发起批次{stagedTargets.length > 0 ? ` (${stagedTargets.length})` : ''}
        </Button>
      </div>
    </header>

    {adminHealth && (adminHealth.reconciling_runs > 0 || adminHealth.webhook_failures_24h > 0) && (
      <OperationsStrip className={adminHealth.reconciling_runs > 0 ? undefined : 'is-info'}>
        <div className="tb-ops-strip-left">
          <span className="tb-ops-dot" />
          <strong>平台运维提醒</strong>
          {adminHealth.reconciling_runs > 0 && <span className="tb-ops-metric">待对账写槽 <strong>{adminHealth.reconciling_runs}</strong></span>}
          {adminHealth.webhook_failures_24h > 0 && <span className="tb-ops-metric">近 24h 告警失败 <strong>{adminHealth.webhook_failures_24h}</strong></span>}
        </div>
        {activeEnvironmentId && <Space size={6} wrap>
          {adminHealth.reconciling_runs > 0 && <Button size="small" onClick={() => setOpsTab('reconciliations')}>查看本环境待核对运行</Button>}
        </Space>}
      </OperationsStrip>
    )}

    <div className="tb-main">
      {/* Crisp KPI Strip on Overview */}
      {view === 'overview' && <div className="tb-kpi-grid">
        <button type="button" className="tb-kpi-card" onClick={() => openRuns()}>
          <div className="tb-kpi-label"><ExperimentOutlined /> 近期运行通过率</div>
          <span className="tb-kpi-value">{passRateText}</span>
          <span className="tb-kpi-sub">{aggregateRuns.runs} 次运行中有 {aggregateRuns.passed} 次通过</span>
          <CoverageBar compact passed={aggregateRuns.passed} failed={aggregateRuns.failed}
            unverified={aggregateRuns.unverified} pending={aggregateRuns.pending + aggregateRuns.reconciling} cancelled={aggregateRuns.cancelled} />
        </button>

        <button type="button" className="tb-kpi-card" onClick={() => {
          setLibraryModule('ALL')
          setLibraryFilter('all')
          setView('cases')
        }}>
          <div className="tb-kpi-label"><FolderOpenOutlined /> 用例断言覆盖率</div>
          <span className="tb-kpi-value">{caseCoverageText}</span>
          <span className="tb-kpi-sub">{readyCasesCount} / {cases.length} 条用例已就绪</span>
        </button>

        <button type="button" className="tb-kpi-card" disabled={!pendingBatches.length || busy}
          onClick={() => void find(pendingBatches[0].id)}>
          <div className="tb-kpi-label"><SyncOutlined /> 待完成运行</div>
          <span className="tb-kpi-value">{aggregateRuns.pending}</span>
          <span className="tb-kpi-sub">最近 {recentBatches.length} 批中有 {pendingBatches.length} 批待完成</span>
        </button>

        <button type="button" className="tb-kpi-card" disabled={!issueBatches.length || busy}
          onClick={() => void find(issueBatches[0].id, 'issues')}>
          <div className="tb-kpi-label"><SafetyCertificateOutlined /> 需关注的批次</div>
          <span className={issueBatches.length ? 'tb-kpi-value tb-attention' : 'tb-kpi-value'}>{issueBatches.length}</span>
          <span className="tb-kpi-sub">{aggregateRuns.failed} 失败 · {aggregateRuns.unverified} 缺证据 · {aggregateRuns.reconciling} 待核对</span>
        </button>
      </div>}

      {/* VIEW 1: DASHBOARD / OVERVIEW */}
      {view === 'overview' && <TestbotOverview
        recentBatches={recentBatches}
        recentBatchesLoading={recentBatchesLoading}
        recentBatchesError={recentBatchesError}
        hasMoreRecentBatches={hasMoreRecentBatches}
        onRefreshBatches={() => void refreshRecentBatches()}
        onLoadMoreBatches={() => void loadMoreRecentBatches()}
        environmentNames={environmentNames}
        onOpenBatch={id => void find(id)}
        moduleSummary={moduleSummary}
        onBrowseModule={(mod, filter) => {
          setLibraryModule(mod)
          setLibraryFilter(filter)
          setView('cases')
        }}
        casesBusy={casesBusy}
        casesError={casesError}
        hasEnvironment={Boolean(activeEnvironment)}
      />}

      {/* VIEW 2: BUSINESS CASES IDE */}
      {view === 'cases' && <CaseLibraryView
        session={session}
        environments={scopedEnvironments}
        environmentId={activeEnvironmentId}
        onEnvironmentChange={switchEnvironment}
        rows={cases}
        busy={casesBusy}
        error={casesError}
        onReload={(id, file) => void loadCases(id, file)}
        request={request}
        initialModule={libraryModule}
        initialFilter={libraryFilter}
        onRunNow={target => void start([target])}
        onStageScript={target => {
          const exists = stagedTargets.some(item =>
            item.environment_id === target.environment_id
            && item.script_id === target.script_id
            && item.revision === target.revision)
          if (!exists && stagedTargets.length >= batchLimit) {
            void message.warning(`每批最多选择 ${batchLimit} 个脚本修订。`)
            return
          }
          if (!exists) {
            setStagedTargets([...stagedTargets, target])
            void message.success(`已将 ${target.script_id}@${target.revision} 加入待提交批次`)
          }
          setLauncherOpen(true)
        }}
        onCreateScriptForCase={(caseId, scriptIds) => {
          setCreateScriptForCase(caseId)
          setScriptIdsFilter(scriptIds)
          setOpenScriptTarget(undefined)
          setScriptsDrawerOpen(true)
        }}
        onManageScripts={scriptIds => {
          setScriptIdsFilter(scriptIds)
          setOpenScriptTarget(undefined)
          setScriptsDrawerOpen(true)
        }}
        onOpenScript={target => {
          setCreateScriptForCase(undefined)
          setScriptIdsFilter(target.script_ids)
          setOpenScriptTarget(target)
          setScriptsDrawerOpen(true)
        }}
      />}

      {/* CI workflow management remains a separate workspace. */}
      {view === 'standard-library' && <StandardCaseLibrary request={request} />}

      {view === 'workflows' && <TestRepositories
        request={request}
        csrf={session.csrf_token}
        environments={scopedEnvironments}
        environmentId={activeEnvironmentId}
        environmentName={activeEnvironment?.name}
        section="workflows"
        onRunNow={target => void start([target])}
        onStageScript={target => {
          const exists = stagedTargets.some(item =>
            item.environment_id === target.environment_id
            && item.script_id === target.script_id
            && item.revision === target.revision)
          if (!exists && stagedTargets.length < batchLimit) {
            setStagedTargets([...stagedTargets, target])
          }
          setLauncherOpen(true)
        }}
        onOpenRun={id => void find(id)}
      />}

      {/* UNIFIED TEST RUNS, COVERAGE & TRACE INSPECTOR */}
      {view === 'runs' && <TestbotRunsView
        batch={batch}
        hasInFlightRuns={hasInFlightRuns}
        autoRefresh={autoRefresh}
        onAutoRefreshChange={setAutoRefresh}
        onSelectBatch={id => void find(id)}
        onRefreshBatch={id => void find(id, runFilter)}
        busy={busy}
        recentBatches={recentBatches}
        recentBatchesLoading={recentBatchesLoading}
        recentBatchesError={recentBatchesError}
        hasMoreRecentBatches={hasMoreRecentBatches}
        onLoadMoreBatches={() => void loadMoreRecentBatches()}
        batchCoverage={batchCoverage}
        trace={trace}
        traceError={traceError}
        diagnosticSummary={diagnosticSummary}
        conclusionBanner={conclusionBanner}
        batchDiff={batchDiff}
        batchDiffError={batchDiffError}
        diffRows={diffRows}
        runFilter={runFilter}
        onRunFilterChange={setRunFilter}
        visibleTraceRuns={visibleTraceRuns}
        focusedRun={focusedRun}
        focusedTrace={focusedTrace}
        inspectorTab={inspectorTab}
        onInspectorTabChange={setInspectorTab}
        onlyAbnormalAssertions={onlyAbnormalAssertions}
        onOnlyAbnormalAssertionsChange={setOnlyAbnormalAssertions}
        environmentNames={environmentNames}
        request={request}
        traceVersion={traceVersion}
        onFocusRun={focusRun}
        onCancelWorkflowBatch={(wfId, batchId) => void cancelWorkflowBatch(wfId, batchId)}
        onRerunWorkflowBatch={(wfId, batchId, scope) => void rerunWorkflowBatch(wfId, batchId, scope)}
        canAdmin={Boolean(adminHealth)}
        onOpenAdminOps={() => setOpsTab('reconciliations')}
      />}
    </div>
    </div>
    <Drawer
      className="testbot-admin-drawer"
      title={(
        <div className="env-modal-head">
          <span className="tb-brand-mark"><PlayCircleOutlined /></span>
          <div className="env-modal-head-copy">
            <span className="env-modal-head-title">发起测试批次</span>
            <span className="env-modal-head-sub">
              {activeEnvironment ? `当前隔离环境：${activeEnvironment.name}` : '选择测试目标并提交执行'}
            </span>
          </div>
        </div>
      )}
      open={launcherOpen}
      onClose={() => setLauncherOpen(false)}
      width="min(100%, 540px)"
      destroyOnHidden
      footer={<div className="tb-composer-actions">
        <Typography.Text type="secondary">已选 {stagedTargets.length} / {batchLimit} 个目标</Typography.Text>
        <Button type="primary" icon={<PlayCircleOutlined aria-hidden />} loading={busy}
          disabled={!activeEnvironment || !stagedTargets.length}
          onClick={() => void start(stagedTargets)}>提交批次</Button>
      </div>}
    >
      {activeEnvironment && <BatchComposer
        key={activeEnvironment.id}
        environment={activeEnvironment}
        request={request}
        targets={stagedTargets}
        onTargetsChange={setStagedTargets}
        limit={batchLimit}
        busy={busy}
      />}
    </Drawer>
    <TestbotAdminDrawer
      key={activeEnvironment?.id}
      environmentId={activeEnvironment?.id}
      environmentName={activeEnvironment?.name}
      session={session}
      open={Boolean(opsTab)}
      initialTab={opsTab}
      onClose={() => { setOpsTab(undefined); setTraceVersion(v => v + 1) }}
    />
    <Drawer title="测试用例脚本" placement="right" width="min(1280px, 96vw)"
      open={scriptsDrawerOpen} onClose={() => {
        setScriptsDrawerOpen(false)
        setCreateScriptForCase(undefined)
        setScriptIdsFilter(undefined)
        setOpenScriptTarget(undefined)
      }} destroyOnHidden>
      {scriptsDrawerOpen && <TestRepositories
        request={request}
        csrf={session.csrf_token}
        environments={scopedEnvironments}
        environmentId={activeEnvironmentId}
        environmentName={activeEnvironment?.name}
        section="scripts"
        createScriptForCase={createScriptForCase}
        scriptIdsFilter={scriptIdsFilter}
        openScriptTarget={openScriptTarget}
        onClearCreateScriptForCase={() => setCreateScriptForCase(undefined)}
        onRunNow={target => void start([target])}
        onStageScript={target => {
          const exists = stagedTargets.some(item => item.environment_id === target.environment_id
            && item.script_id === target.script_id && item.revision === target.revision)
          if (!exists && stagedTargets.length < batchLimit) setStagedTargets([...stagedTargets, target])
          setLauncherOpen(true)
        }}
        onOpenRun={id => { setScriptsDrawerOpen(false); void find(id) }}
      />}
    </Drawer>
  </>
}
