import type { Environment, Session } from '../client'
import { StatusPill, type PillTone } from '../workbench-ui'
export { StatusPill, type Environment, type PillTone, type Session }

export type TestRunEvent = {
  sequence: number
  occurred_at_ms: number
  kind: string
  attempt_id?: string | null
  details: Record<string, unknown>
}

export type RpcStats = { calls: number; errors: number; total_ms: number; max_ms: number }
export type TraceIssue = { kind: string; [key: string]: unknown }
export type TraceAttempt = {
  attempt_id: string
  kind: 'runner' | 'write' | null
  number: number | null
  runner: string | null
  duration_ms: number | null
  outcome: string
  reason: string | null
  rpc: RpcStats
  rpc_errors: { span_id: string; method: string; model?: string | null; operation?: string | null; error_stage: string }[]
}
export type TraceRun = {
  run_id: string
  status: string
  environment: { id: string; name: string; database: string; physical_database: string | null }
  script: { id: string; revision: string; sha256: string; executor: string }
  binding?: { id: string; revision: number | null } | null
  result: { result: string; diagnostic: string; cleanup_ok: boolean; reports_archived: boolean; cases: number } | null
  attempts: TraceAttempt[]
  rpc: RpcStats
  write_claim: { physical_database: string; reference: string; lease_expires_at: number; expired: boolean } | null
  reports: { id: string; name: string; sha256: string }[]
  issues: TraceIssue[]
}
export type WorkflowSource = {
  trigger?: 'schedule' | 'token'
  ref?: string
  commit_sha?: string
  reason?: string
  interval_seconds?: number
}

export type BatchTrace = {
  batch_id: string
  trace_id: string
  request_id?: string
  submitted_by?: string
  workflow_id?: string
  workflow_revision?: number
  rerun_of?: string | null
  rerun_scope?: 'all' | 'unsuccessful'
  source?: WorkflowSource | null
  cancelling?: boolean
  cancellable?: boolean
  conclusion: 'passed' | 'pending' | 'not_passed' | 'cancelled'
  summary: Record<string, number>
  runs: TraceRun[]
}

export type TestRun = {
  id: string
  status: string
  environment_id: string
  script_id: string
  revision: string
  script_digest?: string
  result: {
    result: string
    diagnostic: string
    cleanup_ok: boolean
    reports_archived: boolean
    module_revision?: string
    cases: {
      id: string
      revision: number
      result: string
      assertions: {
        id: string
        expected: unknown
        actual: unknown
        status: string
        evidence?: { source: string; reference: string } | null
      }[]
    }[]
    pytest_tests?: { name: string; status: 'passed' | 'failed' | 'skipped' | 'error'; diagnostic: string }[]
  } | null
}

export type TestBatch = {
  id: string
  all_passed: boolean
  runs: TestRun[]
  workflow_id?: string
  workflow_revision?: number
  rerun_of?: string | null
  rerun_scope?: 'all' | 'unsuccessful'
  source?: WorkflowSource | null
}

export type BatchDiffItem = {
  environment_id: string
  run_id: string
  kind: 'assertion' | 'pytest'
  status: string
  baseline_status: string | null
  current_status: string | null
  case_id?: string
  assertion_id?: string
  test_name?: string
}

export type BatchDiff = {
  batch_id: string
  baseline_batch_id: string | null
  new_failures: BatchDiffItem[]
  fixed: BatchDiffItem[]
  still_failing: BatchDiffItem[]
  unverified: BatchDiffItem[]
}

export type TestTarget = { environment_id: string; script_id: string; revision: string }

export type BatchSummary = {
  id: string
  request_id: string
  submitted_by: string
  created_at: number
  environments: string[]
  scripts: string[]
  executors: string[]
  workflow_id?: string
  workflow_revision?: number
  rerun_of?: string | null
  rerun_scope?: 'all' | 'unsuccessful'
  source?: WorkflowSource | null
  cancelling?: boolean
  cancellable?: boolean
  all_passed: boolean
  conclusion: 'passed' | 'pending' | 'reconciling' | 'not_passed' | 'cancelled'
  duration_ms?: number | null
  counts: { runs: number; passed: number; failed: number; unverified: number; pending: number; reconciling: number; cancelled: number }
}

export type ScriptOption = {
  script_id: string
  path?: string | null
  revision: string
  sha256: string
  executor: string
  scope: 'global' | 'environment'
  case_count: number
}

export type TestCase = {
  id: string
  revision: number
  module?: string
  role?: string
  username?: string
  status: string
  deleted?: boolean
  preconditions?: string
  steps?: string
  expected?: string
  assertions?: { id: string; expected: unknown }[]
}

export type CaseHistory = {
  environment_id: string
  case_id: string
  revisions: TestCase[]
  next_before: number | null
}

export type CaseReferences = {
  environment_id: string
  case_id: string
  latest_revision: number
  latest_deleted: boolean
  scripts: {
    script_id: string
    script_revision: string
    executor: string
    case_revision: number
    stale: boolean
    repository_id: string | null
    path: string | null
    active?: boolean
  }[]
  workflows: {
    workflow_id: string
    workflow_name: string
    repository_id: string
    targets: { script_id: string; revision: string }[]
    active?: boolean
  }[]
}

export type CaseContext = {
  case: TestCase & { assertions: { id: string; expected: unknown }[] }
  environment: { id: string; name: string; write_database_registered: boolean }
  role: { name: string; registered: boolean; company_id: number | null }
  scripts: {
    script_id: string; revision: string; sha256: string; path?: string | null
    repository_id?: string | null; active: boolean
  }[]
}

export type RunLogChunk = {
  sequence: number
  attempt_id: string
  offset_bytes: number
  content: string
  created_at: number
}

export type RunLogsResponse = {
  run_id: string
  status: string
  chunks: RunLogChunk[]
  next_sequence: number
  latest_sequence: number
  total_bytes: number
}

export type TestbotHealthSummary = {
  queued_runs: number
  running_runs: number
  reconciling_runs: number
  webhook_failures_24h: number
}

export type ViewKey = 'overview' | 'cases' | 'workflows' | 'runs'
export type AssetsSubTab = 'cases' | 'scripts' | 'workflows'
export type RunFilter = 'all' | 'issues' | 'passed' | 'reconciling'

export const eventLabels: Record<string, string> = {
  run_created: '运行已创建',
  runner_claimed: 'Runner 已领取',
  runner_claim_rejected: 'Runner 领取被拒绝',
  runner_lease_expired: 'Runner 租约过期回收',
  cancellation_requested: '已请求取消',
  write_package_started: '测试包开始执行',
  physical_database_claimed: '已占用目标数据库',
  physical_database_claim_released: '已释放目标数据库',
  write_claim_expired: '写入租约已过期',
  reconciliation_requested: '进入待核对',
  late_attempt_evidence_archived: '已归档延迟回执',
  odoo_rpc_call: 'Odoo RPC',
  run_finished: '运行已结束',
}

export const testRunLabels: Record<string, string> = {
  test_staged: '等待前置阶段', test_queued: '等待 Runner', test_running: 'Runner 执行中', test_cancelling: '取消中', awaiting_results: '等待导入执行结果',
  reconciling: '待核对', passed: '通过', business_failure: '业务断言失败', unverified: '缺少验证证据',
  zero_collection: '未收集到用例', archive_pending: '报告待归档', cleanup_failed: '清理失败',
  preparation_error: '准备失败', execution_error: '执行失败', timed_out: '执行超时',
  cancelled: '已取消', not_executed: '未执行',
}

export const testResultLabels: Record<string, string> = {
  passed: '通过', failed: '断言失败', business_failure: '业务断言失败', unverified: '缺少验证证据',
  execution_error: '执行失败', cleanup_failed: '清理失败', archive_pending: '报告待归档',
  not_executed: '未执行', preparation_error: '准备失败', zero_collection: '未收集到用例',
  skipped: '跳过', error: '执行错误', cancelled: '已取消',
}

export const issueLabels: Record<string, string> = {
  result_pending: '等待结果', reconciliation_required: '待核对', write_claim_expired: '写入租约过期',
  run_not_passed: '运行未通过', assertion_unverified: '缺少验证证据', assertion_failed: '断言失败',
  pytest_test_failed: 'pytest 断言失败', pytest_test_skipped: 'pytest 用例跳过', pytest_test_error: 'pytest 用例错误',
  cleanup_unconfirmed: '清理未确认', report_missing: '报告缺失', report_digest_mismatch: '报告摘要不一致',
}

export const attemptOutcomeLabels: Record<string, string> = {
  running: '执行中', cancelling: '取消中', finished: '已结束', failed: '执行失败', lease_expired: '租约过期被回收',
  rejected: '领取被拒绝', write_claim_expired: '写入租约过期', reconciling: '待核对',
}

export const executorLabels: Record<string, { label: string; color: string }> = {
  'odoo-readonly-check': { label: '自动化只读 Runner', color: 'geekblue' },
  'odoo-e2e-pytest': { label: 'Odoo E2E (pytest)', color: 'green' },
  'repository-pytest': { label: '仓库 pytest Runner', color: 'blue' },
  manual: { label: '可信包 / 人工核验', color: 'purple' },
}

export function displayTestValue(value: unknown) {
  if (value === undefined) return '—'
  const serialized = JSON.stringify(value, null, 2)
  return serialized === undefined ? String(value) : serialized
}

export function issueText(issue: TraceIssue) {
  const label = issueLabels[issue.kind] ?? issue.kind
  if (issue.case_id) return `${label} · ${String(issue.case_id)}/${String(issue.assertion_id)}`
  if (issue.name) return `${label} · ${String(issue.name)}`
  if (issue.reference) return `${label} · ${String(issue.reference)}`
  if (issue.result) return `${label} · ${testResultLabels[String(issue.result)] ?? String(issue.result)}`
  if (issue.status) return `${label} · ${testRunLabels[String(issue.status)] ?? String(issue.status)}`
  return label
}

export function issueInspectorTab(issue: TraceIssue): 'assertions' | 'timeline' | 'logs' | 'artifacts' {
  if (issue.kind.startsWith('report_')) return 'artifacts'
  if (['result_pending', 'reconciliation_required', 'write_claim_expired', 'cleanup_unconfirmed'].includes(issue.kind)) {
    return 'timeline'
  }
  return 'assertions'
}

export function CoverageBar({ passed, failed, unverified, pending, cancelled = 0, compact = false, showLegend = false, description }: {
  passed: number
  failed: number
  unverified: number
  pending: number
  cancelled?: number
  compact?: boolean
  showLegend?: boolean
  description?: string
}) {
  const total = passed + failed + unverified + pending + cancelled
  const pct = (count: number) => total > 0 ? `${(count / total) * 100}%` : '0%'
  const label = description ?? `通过 ${passed} · 失败 ${failed} · 缺证据 ${unverified} · 待完成/待核对 ${pending} · 已取消 ${cancelled}`
  return <div className="tb-cov-wrap" title={label}>
    <div role="img" aria-label={label} className={`tb-cov-bar${compact ? ' tb-cov-sm' : ''}`}>
      {passed > 0 && <span className="tb-cov-seg-passed" style={{ width: pct(passed) }} />}
      {failed > 0 && <span className="tb-cov-seg-failed" style={{ width: pct(failed) }} />}
      {unverified > 0 && <span className="tb-cov-seg-unverified" style={{ width: pct(unverified) }} />}
      {pending > 0 && <span className="tb-cov-seg-pending" style={{ width: pct(pending) }} />}
      {cancelled > 0 && <span className="tb-cov-seg-cancelled" style={{ width: pct(cancelled) }} />}
    </div>
    {showLegend && <div className="tb-cov-legend">
      <span><i className="tb-cov-dot tb-cov-seg-passed" />通过 {passed}</span>
      <span><i className="tb-cov-dot tb-cov-seg-failed" />失败 {failed}</span>
      <span><i className="tb-cov-dot tb-cov-seg-unverified" />缺证据 {unverified}</span>
      <span><i className="tb-cov-dot tb-cov-seg-pending" />进行中 / 待核对 {pending}</span>
      {cancelled > 0 && <span><i className="tb-cov-dot tb-cov-seg-cancelled" />已取消 {cancelled}</span>}
    </div>}
  </div>
}

export function eventSummary(event: TestRunEvent) {
  const details = event.details
  switch (event.kind) {
    case 'run_created':
      return `脚本 ${String(details.script_id)} · 修订 ${String(details.script_revision)} · ${String(details.status)}`
    case 'runner_claimed':
      return `${details.runner ? `${String(details.runner)} · ` : ''}${details.queue_ms === null
        ? `尝试 ${String(details.attempt_number)}`
        : `尝试 ${String(details.attempt_number)} · 排队 ${String(details.queue_ms)} ms`}`
    case 'runner_claim_rejected':
      return String(details.reason)
    case 'cancellation_requested':
      return details.requested_by ? `发起人 ${String(details.requested_by)}` : '已请求停止'
    case 'write_package_started':
      return `脚本摘要 ${String(details.script_digest).slice(0, 16)}…`
    case 'physical_database_claimed':
      return `${String(details.physical_database)} · ${String(details.reference)}`
    case 'write_claim_expired':
      return `租约截止 ${new Date(Number(details.lease_expires_at) * 1000).toLocaleString()}`
    case 'reconciliation_requested':
      return `业务引用 ${String(details.reference)}`
    case 'late_attempt_evidence_archived':
      return `${String(details.evidence_count)} 项证据 · 制品 ${String(details.artifact_id)}`
    case 'odoo_rpc_call':
      return `${details.model ? `${String(details.model)}.${String(details.operation)}` : `${String(details.service)}.${String(details.method)}`} · ${String(details.duration_ms)} ms${details.status === 'error' ? ` · 失败（${String(details.error_stage)}）` : ''} · span ${String(details.span_id)}`
    case 'run_finished':
      return `${testResultLabels[String(details.result)] ?? String(details.result)} · ${String(details.attempt_duration_ms ?? '—')} ms · ${String(details.evidence_count)} 项证据 · ${String(details.case_count)} 个用例`
    case 'runner_lease_expired':
      return `尝试耗时 ${String(details.attempt_duration_ms ?? '—')} ms`
    default:
      return ''
  }
}

export function statusPillTone(status: string, hasResult = false): PillTone {
  if (status === 'passed' || status === 'ready' || status === 'delivered') return 'passed'
  if (status === 'cancelled' || status === 'deleted') return 'neutral'
  if (status === 'reconciling' || status === 'unverified' || status === 'archive_pending'
    || status === 'test_cancelling' || status === 'needs_expectations') return 'warn'
  if (status === 'test_staged' || status === 'test_running' || status === 'test_queued' || status === 'pending' || status === 'awaiting_results') {
    return hasResult ? 'warn' : 'running'
  }
  return hasResult || status === 'not_passed' || status === 'failed' || status === 'business_failure' ? 'failed' : 'neutral'
}

export function formatDurationMs(ms?: number | null): string {
  if (ms == null) return '—'
  if (ms < 1000) return `${ms} ms`
  const sec = ms / 1000
  if (sec < 60) return `${sec.toFixed(1)} s`
  const totalSec = Math.round(sec)
  return `${Math.floor(totalSec / 60)}m ${totalSec % 60}s`
}

export function formatRelativeTime(epochSec: number): string {
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - epochSec))
  if (diff < 60) return '刚刚'
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`
  if (diff < 86400 * 7) return `${Math.floor(diff / 86400)} 天前`
  return new Date(epochSec * 1000).toLocaleDateString()
}
