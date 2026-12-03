import { useEffect, useMemo, useState } from 'react'
import {
  Alert, App, Button, Checkbox, Descriptions, Dropdown, Empty, Form, Input, InputNumber, Modal, Popconfirm, Select,
  Space, Spin, Table, Tooltip, Typography,
} from 'antd'
import {
  BellOutlined, CheckOutlined, EditOutlined, PlayCircleOutlined, PlusOutlined, SearchOutlined,
  SettingOutlined, SyncOutlined, ThunderboltOutlined,
} from '@ant-design/icons'
import type { TestbotApiRequest } from './run-artifacts'
import { StatusPill, formatDurationMs, statusPillTone, type TestTarget } from './testbot/types'

type Repository = {
  id: string; environment_id: string; slug: string; name: string; revision: number; active: boolean
  can_edit?: boolean
}
type RepositoryForm = Pick<Repository, 'name' | 'environment_id' | 'slug' | 'active'>
type Script = {
  path: string; script_id: string; script_revision: string; executor: string; sha256: string; active: boolean
  cases?: { case_id: string; revision: number }[]
}
type ScriptSource = Script & { revision: number; content: string }
type ScriptForm = { path: string; content: string; caseIds?: string[] }
type RepositoryCase = {
  id: string; revision: number; status: string; module: string; role: string
  preconditions: string; steps: string; expected: string
}
type ScriptHistory = {
  path: string; current_revision: number; active: boolean; can_restore: boolean; next_before: number | null
  revisions: { revision: number; sha256: string; executor: string }[]
}
type JobTarget = { environment_id: string; script_id: string; revision: string; stage?: number }
type WebhookConfig = { url: string; kind: 'webhook' | 'wecom' | 'feishu' | 'dingtalk'; secret_ref?: string | null }
type WebhookDelivery = {
  id: string; workflow_id: string; batch_id: string | null; event: string; webhook_kind: string
  attempts: number; status: string; http_status: number | null; error: string | null
  created_at: number; delivered_at: number | null
}
type Workflow = {
  id: string; name: string; revision: number; targets: JobTarget[]
  schedule_interval_seconds?: number | null
  next_run_at?: number | null
  last_scheduled_at?: number | null
  trigger_enabled?: boolean
  fail_fast?: boolean
  timeout_seconds?: number | null
  max_retries?: number
  webhook?: WebhookConfig | null
}
type WorkflowRun = {
  id: string; created_at: number; conclusion: string; rerun_of: string | null; workflow_revision: number
  rerun_scope?: 'all' | 'unsuccessful'
  duration_ms?: number | null
  cancelling: boolean; cancellable: boolean
  source: { trigger?: 'schedule' | 'token'; ref?: string; commit_sha?: string; reason?: string; interval_seconds?: number } | null
}
type WorkflowAnalytics = {
  workflow_id: string
  batch_count: number
  completed_count: number
  pass_rate: number | null
  average_duration_ms: number | null
  p95_duration_ms: number | null
  trend: { batch_id: string; conclusion: string; duration_ms: number | null }[]
  flaky_tests: {
    environment_id: string; kind: string; case_id: string | null; assertion_id: string | null
    test_name: string | null; runs: number; flips: number; failures: number
  }[]
}
type DispatchForm = { ref?: string; commit_sha?: string }
type QueueCounts = {
  queued_checks: number; running_checks: number
  queued_pytest: number; running_pytest: number
  queued_e2e?: number; running_e2e?: number
}

const targetKey = (target: JobTarget) => JSON.stringify([target.environment_id, target.script_id, target.revision])

const conclusions: Record<string, { label: string; color: string }> = {
  passed: { label: '通过', color: 'green' }, pending: { label: '执行中', color: 'blue' },
  reconciling: { label: '待核对', color: 'gold' }, not_passed: { label: '未通过', color: 'red' },
  cancelled: { label: '已取消', color: 'default' },
}

const schedulePresets: { value: number; label: string }[] = [
  { value: 0, label: '关闭定时巡检' },
  { value: 900, label: '每 15 分钟' },
  { value: 3600, label: '每小时' },
  { value: 21600, label: '每 6 小时' },
  { value: 86400, label: '每日巡检 (24h)' },
]

function formatSchedule(seconds?: number | null): string {
  if (!seconds) return '手动 / 触发器执行'
  const preset = schedulePresets.find(item => item.value === seconds)
  if (preset) return preset.label
  if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`
  if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`
  return `每 ${seconds} 秒`
}

function detectWebhookKind(url: string): WebhookConfig['kind'] | undefined {
  const lower = url.toLowerCase()
  if (lower.includes('qyapi.weixin.qq.com')) return 'wecom'
  if (lower.includes('feishu.cn') || lower.includes('larksuite.com')) return 'feishu'
  if (lower.includes('dingtalk.com')) return 'dingtalk'
  return undefined
}

function buildGeneratedScript(selectedIds: string[], allCases: RepositoryCase[], existingCount: number): { path: string; content: string } {
  if (!selectedIds.length) {
    const idx = String(existingCount + 1).padStart(2, '0')
    return {
      path: `tests/test_smoke_${idx}.py`,
      content: 'def test_smoke_check():\n    assert True\n',
    }
  }
  const picked = selectedIds.map(id => allCases.find(c => c.id === id)).filter((c): c is RepositoryCase => Boolean(c))
  const firstSlug = selectedIds[0].toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '') || 'e2e'
  const path = selectedIds.length === 1
    ? `tests/test_${firstSlug}.py`
    : `tests/test_${firstSlug}_suite_${selectedIds.length}.py`
  const fns = (picked.length ? picked : selectedIds.map(id => ({ id, steps: '', expected: '', role: 'default' }))).map(c => {
    const fnSlug = c.id.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '') || 'case'
    const stepLines = (c.steps || '')
      .split(/\r?\n/)
      .map(s => s.trim())
      .filter(Boolean)
      .map(s => `    # ${s}`)
      .join('\n')
    return [
      `@pytest.mark.case(${JSON.stringify(c.id)})`,
      `def test_${fnSlug}(e2e_case, odoo_page, odoo_rpc):`,
      c.expected ? `    """${c.expected.replace(/"/g, "'")}"""` : '',
      stepLines || '    # Execute Odoo E2E scenario',
      '    uid, execute = odoo_rpc(role=e2e_case.role)',
      '    assert uid is not None',
    ].filter(Boolean).join('\n')
  })
  return {
    path,
    content: ['import pytest', '', '', fns.join('\n\n\n'), ''].join('\n'),
  }
}

export function TestRepositories({
  request, csrf, environments, environmentId, environmentName, section = 'all',
  createScriptForCase, scriptIdsFilter, openScriptTarget,
  onClearCreateScriptForCase, onRunNow, onStageScript, onOpenRun,
}: {
  request: TestbotApiRequest
  csrf: string
  environments: { id: string; name: string }[]
  environmentId?: string
  environmentName?: string
  section?: 'all' | 'scripts' | 'workflows'
  createScriptForCase?: string
  scriptIdsFilter?: string[]
  openScriptTarget?: { repository_id: string; path: string; revision: number }
  onClearCreateScriptForCase?: () => void
  onRunNow?: (target: TestTarget) => void
  onStageScript?: (target: TestTarget) => void
  onOpenRun: (id: string) => void
}) {
  const [repos, setRepos] = useState<Repository[]>([])
  const [repoId, setRepoId] = useState<string>()
  const [defaultRepoLoading, setDefaultRepoLoading] = useState(false)
  const [scripts, setScripts] = useState<Script[]>([])
  const [scriptQuery, setScriptQuery] = useState('')
  const [scriptStatusFilter, setScriptStatusFilter] = useState<'all' | 'active' | 'archived'>('all')
  const [selectedPath, setSelectedPath] = useState<string>()
  const [inlineEditing, setInlineEditing] = useState(false)
  const [inlineDraft, setInlineDraft] = useState('')
  const [workflows, setWorkflows] = useState<Workflow[]>([])
  const [workflowId, setWorkflowId] = useState<string>()
  const [history, setHistory] = useState<WorkflowRun[]>([])
  const [analytics, setAnalytics] = useState<WorkflowAnalytics>()
  const { message } = App.useApp()
  const [queue, setQueue] = useState<QueueCounts>()
  const [error, setError] = useState<string>()
  const [modalError, setModalError] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [version, setVersion] = useState(0)
  const [edit, setEdit] = useState<'new' | 'edit'>()
  const [workflowEdit, setWorkflowEdit] = useState<'new' | Workflow>()
  const [workflowForm] = Form.useForm()
  const [scriptForm] = Form.useForm<ScriptForm>()
  const [showDispatch, setShowDispatch] = useState(false)
  const [issuedToken, setIssuedToken] = useState<{ workflowId: string; workflowName: string; token: string }>()
  const [deliveriesOpen, setDeliveriesOpen] = useState(false)
  const [deliveries, setDeliveries] = useState<WebhookDelivery[]>([])
  const [deliveriesLoading, setDeliveriesLoading] = useState(false)
  const [scriptHistory, setScriptHistory] = useState<ScriptHistory>()
  const [sourceRevision, setSourceRevision] = useState<number>()
  const [source, setSource] = useState<ScriptSource>()
  const [sourceLoading, setSourceLoading] = useState(false)
  const [newScriptOpen, setNewScriptOpen] = useState(false)
  const [prefillCaseIds, setPrefillCaseIds] = useState<string[]>()
  const [repositoryCases, setRepositoryCases] = useState<RepositoryCase[]>()
  const [pending, setPending] = useState<{ key: string; requestId: string }>()

  const repo = repos.find(item => item.id === repoId)
  const canEditScripts = Boolean(repo?.active && repo.can_edit)
  const workflow = workflows.find(item => item.id === workflowId)
  const editingWorkflow = workflowEdit === 'new' ? undefined : workflowEdit
  const activeScripts = useMemo(() => scripts.filter(item => item.active), [scripts])

  const targetOptions = new Map<string, JobTarget>()
  if (repo) {
    for (const script of activeScripts) {
      const target = { environment_id: repo.environment_id, script_id: script.script_id, revision: script.script_revision }
      targetOptions.set(targetKey(target), target)
    }
  }
  for (const target of editingWorkflow?.targets ?? []) targetOptions.set(targetKey(target), target)

  const root = '/test-repositories'
  const repoPath = root + '/' + repoId

  useEffect(() => {
    const controller = new AbortController()
    const options = { signal: controller.signal }
    setDefaultRepoLoading(true)
    const loadAll = async () => {
      try {
        let defaultRepo: Repository | undefined
        if (environmentId) {
          defaultRepo = await request<Repository>(
            `/environments/${encodeURIComponent(environmentId)}/test-repository`,
            options,
          )
        }
        const items = await request<Repository[]>(root + '?include_archived=true&include_permissions=true', options)
        if (controller.signal.aborted) return
        const scoped = environmentId ? items.filter(item => item.environment_id === environmentId) : items
        const finalList = scoped.length > 0 ? scoped : (defaultRepo ? [defaultRepo] : items)
        setRepos(finalList)
        setRepoId(current => {
          if (openScriptTarget && finalList.some(item => item.id === openScriptTarget.repository_id)) {
            return openScriptTarget.repository_id
          }
          if (current && finalList.some(item => item.id === current)) return current
          return defaultRepo?.id ?? finalList[0]?.id
        })
        setError(undefined)
      } catch (cause) {
        if (!controller.signal.aborted) setError((cause as Error).message)
      } finally {
        if (!controller.signal.aborted) setDefaultRepoLoading(false)
      }
    }
    void loadAll()
    return () => controller.abort()
  }, [environmentId, openScriptTarget?.repository_id, request, version])

  useEffect(() => {
    if (!createScriptForCase || !repo || !canEditScripts) return
    setModalError(undefined)
    setRepositoryCases(undefined)
    setPrefillCaseIds([createScriptForCase])
    setNewScriptOpen(true)
    onClearCreateScriptForCase?.()
  }, [canEditScripts, createScriptForCase, onClearCreateScriptForCase, repo])

  useEffect(() => {
    if (!repoId) return
    const controller = new AbortController()
    const options = { signal: controller.signal }
    Promise.all([
      request<Script[]>(repoPath + '/scripts?include_archived=true', options),
      request<Workflow[]>(repoPath + '/workflows', options),
    ]).then(([files, definitions]) => {
      if (controller.signal.aborted) return
      setScripts(files)
      setSelectedPath(current => openScriptTarget && files.some(f => f.path === openScriptTarget.path)
        ? openScriptTarget.path
        : files.some(f => f.path === current) ? current : files[0]?.path)
      setWorkflows(definitions)
      setWorkflowId(current => definitions.some(item => item.id === current) ? current : definitions[0]?.id)
    }).catch((cause: Error) => { if (!controller.signal.aborted) setError(cause.message) })
    return () => controller.abort()
  }, [openScriptTarget?.path, repoId, repoPath, request, version])

  // Inline source & history loader for selected script in the 2-pane Script Workbench
  useEffect(() => {
    if (!selectedPath || !repoId || section === 'workflows') {
      setScriptHistory(undefined)
      setSource(undefined)
      return
    }
    const controller = new AbortController()
    setSourceLoading(true)
    setInlineEditing(false)
    const params = new URLSearchParams({ path: selectedPath })
    request<ScriptHistory>(repoPath + '/script/history?' + params, { signal: controller.signal }).then(page => {
      if (controller.signal.aborted) return
      setScriptHistory(page)
      const targetRevision = openScriptTarget?.repository_id === repoId && openScriptTarget.path === selectedPath
        ? openScriptTarget.revision
        : page.revisions[0]?.revision
      setSourceRevision(targetRevision)
      if (targetRevision !== undefined) {
        return request<ScriptSource>(
          repoPath + '/script?' + new URLSearchParams({ path: selectedPath, revision: String(targetRevision) }),
          { signal: controller.signal },
        ).then(item => {
          if (!controller.signal.aborted) setSource(item)
        })
      }
    }).catch((cause: Error) => {
      if (!controller.signal.aborted) setError(cause.message)
    }).finally(() => {
      if (!controller.signal.aborted) setSourceLoading(false)
    })
    return () => controller.abort()
  }, [openScriptTarget, repoId, repoPath, request, section, selectedPath, version])

  const loadSpecificRevision = (path: string, rev: number) => {
    if (!repoId) return
    setSourceRevision(rev)
    setInlineEditing(false)
    setSourceLoading(true)
    request<ScriptSource>(repoPath + '/script?' + new URLSearchParams({ path, revision: String(rev) }))
      .then(item => setSource(item))
      .catch((cause: Error) => setError(cause.message))
      .finally(() => setSourceLoading(false))
  }

  const activeRepoEnvId = repo?.environment_id ?? environmentId
  useEffect(() => {
    if (!activeRepoEnvId) {
      setQueue(undefined)
      return
    }
    const controller = new AbortController()
    const loadQueue = () => request<{ queue: QueueCounts }>(
      `/environments/${encodeURIComponent(activeRepoEnvId)}/test-runners`,
      { signal: controller.signal },
    ).then(info => { if (!controller.signal.aborted) setQueue(info.queue) }).catch(() => undefined)
    void loadQueue()
    const timer = window.setInterval(() => void loadQueue(), 5000)
    return () => { controller.abort(); window.clearInterval(timer) }
  }, [activeRepoEnvId, request, version])

  useEffect(() => {
    if (!workflowId) return
    const controller = new AbortController()
    const load = () => request<WorkflowRun[]>('/test-workflows/' + workflowId + '/runs', { signal: controller.signal })
      .then(items => { if (!controller.signal.aborted) setHistory(items) })
      .catch((cause: Error) => { if (!controller.signal.aborted) setError(cause.message) })
    void load()
    const timer = window.setInterval(() => void load(), 3000)
    return () => { controller.abort(); window.clearInterval(timer) }
  }, [request, version, workflowId])

  useEffect(() => {
    if (!deliveriesOpen || !workflowId) return
    const controller = new AbortController()
    setDeliveries([])
    setDeliveriesLoading(true)
    request<WebhookDelivery[]>(`/test-workflows/${workflowId}/webhook/deliveries?limit=20`, { signal: controller.signal })
      .then(items => { if (!controller.signal.aborted) setDeliveries(items) })
      .catch((cause: Error) => { if (!controller.signal.aborted) void message.error(cause.message) })
      .finally(() => { if (!controller.signal.aborted) setDeliveriesLoading(false) })
    return () => controller.abort()
  }, [deliveriesOpen, message, request, workflowId])

  useEffect(() => {
    setAnalytics(undefined)
    if (!workflowId) return
    const controller = new AbortController()
    request<WorkflowAnalytics>(`/test-workflows/${workflowId}/analytics?limit=30`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setAnalytics(result) })
      .catch(() => { if (!controller.signal.aborted) setAnalytics(undefined) })
    return () => controller.abort()
  }, [request, version, workflowId])

  useEffect(() => {
    if (!newScriptOpen || !activeRepoEnvId) return
    const controller = new AbortController()
    request<RepositoryCase[]>(`/environments/${encodeURIComponent(activeRepoEnvId)}/test-cases`, { signal: controller.signal })
      .then(items => {
        if (controller.signal.aborted) return
        const ready = items.filter(item => item.status === 'ready')
        setRepositoryCases(ready)
        if (prefillCaseIds?.length) {
          const gen = buildGeneratedScript(prefillCaseIds, ready, scripts.length)
          scriptForm.setFieldsValue({ caseIds: prefillCaseIds, path: gen.path, content: gen.content })
        } else if (!scriptForm.isFieldTouched('path') && !scriptForm.isFieldTouched('content')) {
          const autoCase = ready.length === 1 ? [ready[0].id] : []
          const gen = buildGeneratedScript(autoCase, ready, scripts.length)
          scriptForm.setFieldsValue({ caseIds: autoCase, path: gen.path, content: gen.content })
        }
      })
      .catch((cause: Error) => { if (!controller.signal.aborted) setError(cause.message) })
    return () => controller.abort()
  }, [activeRepoEnvId, newScriptOpen, prefillCaseIds, request, scriptForm, scripts.length])

  const staleTargetsCount = useMemo(() => {
    if (!workflow) return 0
    return workflow.targets.filter(target => {
      const head = scripts.find(item => item.script_id === target.script_id && item.active)
      return Boolean(head && head.script_revision !== target.revision)
    }).length
  }, [scripts, workflow])

  const ciStats = useMemo(() => {
    const finished = history.filter(item => item.conclusion === 'passed' || item.conclusion === 'not_passed')
    const passed = finished.filter(item => item.conclusion === 'passed').length
    let failStreak = 0
    for (const item of finished) {
      if (item.conclusion === 'not_passed') failStreak += 1
      else break
    }
    return {
      passRate: finished.length > 0 ? `${Math.round((passed / finished.length) * 100)}%` : '—',
      completedCount: finished.length,
      failStreak,
    }
  }, [history])

  const changeRepository = (id: string) => {
    setInlineEditing(false)
    setRepoId(id)
    setScriptQuery('')
    setSelectedPath(undefined)
    setWorkflowId(undefined)
    setScripts([])
    setWorkflows([])
    setHistory([])
  }

  const write = <T,>(path: string, method: string, payload?: object) => request<T>(path, {
    method,
    headers: {
      ...(payload !== undefined ? { 'Content-Type': 'application/json' } : {}),
      'X-CSRF-Token': csrf,
    },
    body: payload !== undefined ? JSON.stringify(payload) : undefined,
  })

  const mutate = async (action: () => Promise<void>, onError: (msg?: string) => void = setError) => {
    setBusy(true)
    onError(undefined)
    try {
      await action()
      setVersion(value => value + 1)
    } catch (cause) {
      onError((cause as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const withRequestId = async <T,>(path: string, payload: object) => {
    const key = JSON.stringify({ path, payload })
    const requestId = pending?.key === key ? pending.requestId : crypto.randomUUID()
    setPending({ key, requestId })
    const result = await write<T>(path, 'POST', { ...payload, request_id: requestId })
    setPending(undefined)
    return result
  }

  const dispatchNow = (values: DispatchForm = {}) => mutate(async () => {
    if (!workflowId) return
    const path = '/test-workflows/' + workflowId + '/runs'
    const result = await withRequestId<{ id: string }>(path, {
      ref: values.ref?.trim() || undefined,
      commit_sha: values.commit_sha?.trim() || undefined,
    })
    setShowDispatch(false)
    onOpenRun(result.id)
  }, values.ref || values.commit_sha ? setModalError : setError)

  const rerun = (batchId: string, scope: 'all' | 'unsuccessful') => mutate(async () => {
    const path = '/test-workflows/' + workflowId + '/runs/' + batchId + '/rerun'
    const result = await withRequestId<{ id: string }>(path, { scope })
    onOpenRun(result.id)
  })

  const quickCreateSuiteWorkflow = () => {
    if (!repo || !activeScripts.length) return
    void mutate(async () => {
      const targets = activeScripts.slice(0, 32).map(s => ({
        environment_id: repo.environment_id,
        script_id: s.script_id,
        revision: s.script_revision,
      }))
      const wfName = workflows.length === 0
        ? `${environmentName ?? repo.environment_id} 自动化巡检`
        : `${environmentName ?? repo.environment_id} 巡检 #${workflows.length + 1}`
      const saved = await withRequestId<Workflow>(repoPath + '/workflows', {
        name: wfName.slice(0, 120),
        targets,
        schedule_interval_seconds: 86400,
        fail_fast: false,
        max_retries: 0,
        timeout_seconds: null,
        webhook: null,
      })
      setHistory([])
      setWorkflowId(saved.id)
      void message.success(`已一键创建工作流「${saved.name}」（包含 ${targets.length} 个活跃脚本）`)
    })
  }

  const showScripts = section === 'all' || section === 'scripts'
  const showWorkflows = section === 'all' || section === 'workflows'
  const query = scriptQuery.trim().toLowerCase()
  const caseScripts = scriptIdsFilter
    ? scripts.filter(script => scriptIdsFilter.includes(script.script_id))
    : scripts
  const visibleScripts = caseScripts.filter(script =>
    (scriptStatusFilter === 'all' || (scriptStatusFilter === 'active') === script.active)
    && (!query || script.path.toLowerCase().includes(query) || script.script_id.toLowerCase().includes(query)),
  )
  const activeScriptMeta = scripts.find(s => s.path === selectedPath)
  const queued = queue ? (queue.queued_e2e ?? 0) + queue.queued_pytest + queue.queued_checks : 0
  const running = queue ? (queue.running_e2e ?? 0) + queue.running_pytest + queue.running_checks : 0

  const repoControls = repo && <Space size={4}>
    {repos.length > 1 && <Select size="small" aria-label="测试仓库" value={repoId} onChange={changeRepository}
      options={repos.map(item => ({ value: item.id, label: item.name + (item.active ? '' : '（已停用）') }))} />}
    <Tooltip title={`已自动绑定仓库：${repo.name} (${repo.slug})`}>
      <Button size="small" type="text" icon={<SettingOutlined />} onClick={() => { setModalError(undefined); setEdit('edit') }} />
    </Tooltip>
  </Space>

  return <>
    {error && <Alert type="error" showIcon message={error} closable onClose={() => setError(undefined)} style={{ borderRadius: 0 }} />}

    {!repo && <div className="tb-panel-head">
      <span>{defaultRepoLoading ? '正在自动绑定环境测试仓库…' : '当前环境暂无测试仓库'}</span>
      {!defaultRepoLoading && <Button size="small" type="primary" onClick={() => { setModalError(undefined); setEdit('new') }}>初始化仓库</Button>}
    </div>}

    {/* ── VIEW A: 2-Pane Live Script Workbench ─────────────────────── */}
    {repo && showScripts && <div className="tb-split-workbench" role="region" aria-label="自动化脚本工作台">
      <aside className="tb-split-rail">
        <div className="tb-ide-pane-head" style={{ gap: 6 }}>
          <Input size="small" allowClear prefix={<SearchOutlined style={{ color: '#94a3b8' }} />}
            aria-label="搜索脚本" placeholder="搜索脚本路径…"
            value={scriptQuery} onChange={event => setScriptQuery(event.target.value)} style={{ flex: 1 }} />
          <Select size="small" aria-label="按脚本状态筛选" value={scriptStatusFilter}
            onChange={setScriptStatusFilter} style={{ width: 112 }} options={[
              { value: 'all', label: '全部状态' },
              { value: 'active', label: '可用' },
              { value: 'archived', label: '已归档' },
            ]} />
          {canEditScripts && <Button size="small" type="primary" icon={<PlusOutlined />} onClick={() => {
            setModalError(undefined)
            setPrefillCaseIds(undefined)
            scriptForm.resetFields()
            setNewScriptOpen(true)
          }}>新建脚本</Button>}
          {repoControls}
        </div>

        {visibleScripts.length === 0 ? (
          <div style={{ padding: '44px 16px' }}>
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={
              caseScripts.length === 0 ? '该用例暂无关联脚本'
                : query ? '没有匹配的脚本' : '没有符合所选状态的脚本'
            }>
              {!query && scriptStatusFilter === 'all' && caseScripts.length === 0 && canEditScripts && <Button size="small" type="primary" icon={<PlusOutlined />} onClick={() => {
                setModalError(undefined)
                setPrefillCaseIds(undefined)
                scriptForm.resetFields()
                setNewScriptOpen(true)
              }}>新建首个脚本</Button>}
            </Empty>
          </div>
        ) : (
          <div className="tb-case-list">
            {visibleScripts.map(row => {
              const isSelected = row.path === selectedPath
              return <div
                key={row.script_id}
                role="button"
                tabIndex={0}
                className={`tb-case-row${isSelected ? ' is-active' : ''}`}
                onClick={() => setSelectedPath(row.path)}
                onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setSelectedPath(row.path) } }}
              >
                <div className="tb-case-row-top">
                  <div className="tb-case-row-id">
                    <strong>{row.path}</strong>
                    <span className="tb-rev-chip">{row.script_revision}</span>
                  </div>
                  {row.active ? <StatusPill tone="passed">可用</StatusPill> : <StatusPill tone="neutral">已归档</StatusPill>}
                </div>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: 2 }}>
                  <span className="tb-exec-chip">
                    {row.executor === 'odoo-e2e-pytest' ? 'Odoo E2E (pytest)' : row.executor === 'repository-pytest' ? '离线 pytest' : '可信执行包'}
                  </span>
                  {row.active && (onRunNow || onStageScript) && (
                    <Space size={4} onClick={e => e.stopPropagation()}>
                      {onRunNow && <Button type="link" size="small" icon={<PlayCircleOutlined />} style={{ padding: 0, height: 20 }}
                        onClick={() => onRunNow({
                          environment_id: repo.environment_id, script_id: row.script_id, revision: row.script_revision,
                        })}>立即运行</Button>}
                    </Space>
                  )}
                </div>
              </div>
            })}
          </div>
        )}
      </aside>

      <div className="tb-split-main">
        <div className="tb-ide-pane-head">
          <div className="tb-ide-pane-title">
            {selectedPath ? <>
              <Typography.Text strong style={{ fontSize: 13.5 }}>{selectedPath}</Typography.Text>
              {scriptHistory && <Select size="small" aria-label="脚本修订" value={sourceRevision} style={{ width: 82 }}
                options={[
                  ...(sourceRevision !== undefined && !scriptHistory.revisions.some(item => item.revision === sourceRevision)
                    ? [{ value: sourceRevision, label: `r${sourceRevision}` }]
                    : []),
                  ...scriptHistory.revisions.map(item => ({ value: item.revision, label: `r${item.revision}` })),
                ]}
                onChange={rev => loadSpecificRevision(selectedPath, rev)} />}
              {source?.cases?.map(c => <span key={c.case_id} className="tb-rev-chip">{c.case_id}@r{c.revision}</span>)}
            </> : <span>脚本源码检视</span>}
          </div>

          {selectedPath && source && <Space size={6} wrap>
            {activeScriptMeta?.active && onRunNow && !inlineEditing && (
              <Button size="small" type="primary" icon={<PlayCircleOutlined />}
                onClick={() => onRunNow({
                  environment_id: repo.environment_id,
                  script_id: source.script_id,
                  revision: `r${source.revision}`,
                })}>立即运行</Button>
            )}
            {activeScriptMeta?.active && onStageScript && !inlineEditing && (
              <Button size="small" onClick={() => onStageScript({
                environment_id: repo.environment_id,
                script_id: source.script_id,
                revision: `r${source.revision}`,
              })}>+ 加入批次</Button>
            )}
            {canEditScripts && scriptHistory?.active && source.revision === scriptHistory.current_revision && (
              inlineEditing ? <>
                <Button size="small" type="primary" icon={<CheckOutlined />} loading={busy}
                  onClick={() => void mutate(async () => {
                    await write(repoPath + '/script', 'PUT', {
                      path: selectedPath,
                      content: inlineDraft,
                      expected_revision: source.revision,
                    })
                    setInlineEditing(false)
                    void message.success(`已保存新修订 r${source.revision + 1}`)
                  })}>保存新修订</Button>
                <Button size="small" onClick={() => setInlineEditing(false)}>取消</Button>
              </> : <>
                <Button size="small" icon={<EditOutlined />} onClick={() => {
                  setInlineDraft(source.content)
                  setInlineEditing(true)
                }}>在线编辑</Button>
                <Popconfirm title={`归档 ${selectedPath}？`} okText="确认归档" cancelText="取消"
                  onConfirm={() => void mutate(async () => {
                    await write(repoPath + '/script/archive?' + new URLSearchParams({ path: selectedPath }), 'POST', {
                      expected_revision: source.revision,
                    })
                  })}>
                  <Button size="small" danger loading={busy}>归档</Button>
                </Popconfirm>
              </>
            )}
            {canEditScripts && scriptHistory && (!scriptHistory.active || source.revision !== scriptHistory.current_revision) && (
              <Popconfirm title={`将 r${source.revision} 恢复为最新活跃修订？`} okText="确认恢复" cancelText="取消"
                onConfirm={() => void mutate(async () => {
                  await write(repoPath + '/script/restore?' + new URLSearchParams({ path: selectedPath }), 'POST', {
                    revision: source.revision, expected_revision: scriptHistory.current_revision,
                  })
                })}>
                <Button size="small" loading={busy}>恢复此修订</Button>
              </Popconfirm>
            )}
          </Space>}
        </div>

        <div className="tb-ide-inspector-body" style={{ display: 'flex', flexDirection: 'column' }}>
          {!selectedPath ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="从左侧选择或新建自动化脚本，直接在此预览与在线编辑源码" />
          ) : (
            <Spin spinning={sourceLoading}>
              {inlineEditing ? (
                <Input.TextArea
                  value={inlineDraft}
                  onChange={e => setInlineDraft(e.target.value)}
                  spellCheck={false}
                  autoSize={{ minRows: 22, maxRows: 34 }}
                  style={{
                    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
                    fontSize: 12.5,
                    lineHeight: 1.6,
                    background: '#0b1120',
                    color: '#e2e8f0',
                    borderColor: '#1e293b',
                  }}
                />
              ) : source ? (
                <div className="tb-terminal" style={{ flex: 1 }}>
                  <div className="tb-terminal-bar">
                    <span>{selectedPath} · r{source.revision}</span>
                    <Typography.Text style={{ color: '#cbd5e1', fontSize: 12 }} copyable={{ text: source.content }}>
                      复制源码
                    </Typography.Text>
                  </div>
                  <pre className="tb-terminal-pre" style={{ maxHeight: 'calc(100vh - 230px)' }}>{source.content}</pre>
                </div>
              ) : null}
            </Spin>
          )}
        </div>
      </div>
    </div>}

    {/* ── VIEW B: 2-Pane CI Workflows Workbench ────────────────────── */}
    {repo && showWorkflows && <div className="tb-split-workbench" role="region" aria-label="CI 工作流工作台">
      <aside className="tb-split-rail">
        <div className="tb-ide-pane-head" style={{ gap: 6 }}>
          <span className="tb-ide-pane-title">CI 工作流 ({workflows.length})</span>
          <Space size={4}>
            {canEditScripts && activeScripts.length > 0 && (
              <Tooltip title="自动将当前仓库全部活跃脚本打包为每日巡检工作流，免手填表单">
                <Button size="small" type="primary" ghost icon={<ThunderboltOutlined />} loading={busy}
                  onClick={quickCreateSuiteWorkflow}>一键巡检</Button>
              </Tooltip>
            )}
            <Button size="small" type="primary" icon={<PlusOutlined />}
              disabled={!repo.active || !activeScripts.length}
              onClick={() => { setModalError(undefined); setWorkflowEdit('new') }}>新建</Button>
            {repoControls}
          </Space>
        </div>

        {workflows.length === 0 ? (
          <div style={{ padding: '44px 16px' }}>
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={activeScripts.length ? '暂无 CI 工作流' : '请先在「自动化脚本」创建至少一个脚本'}>
              {canEditScripts && activeScripts.length > 0 && (
                <Button size="small" type="primary" icon={<ThunderboltOutlined />} loading={busy}
                  onClick={quickCreateSuiteWorkflow}>
                  一键生成全量回归巡检
                </Button>
              )}
            </Empty>
          </div>
        ) : (
          <div className="tb-case-list" style={{ flex: 1 }}>
            {workflows.map(item => {
              const isSelected = item.id === workflowId
              return <button
                key={item.id}
                type="button"
                className={`tb-case-row${isSelected ? ' is-active' : ''}`}
                onClick={() => { setHistory([]); setWorkflowId(item.id) }}
              >
                <div className="tb-case-row-top">
                  <div className="tb-case-row-id">
                    <strong>{item.name}</strong>
                    <span className="tb-rev-chip">r{item.revision}</span>
                  </div>
                  <StatusPill tone={item.schedule_interval_seconds ? 'accent' : 'neutral'} dot={Boolean(item.schedule_interval_seconds)}>
                    {item.schedule_interval_seconds ? formatSchedule(item.schedule_interval_seconds) : '按需触发'}
                  </StatusPill>
                </div>
                <div className="tb-case-row-foot">
                  <span>{item.targets.length} 个任务目标</span>
                  {item.webhook?.url && <><span>·</span><span>已配告警</span></>}
                  {item.trigger_enabled && <><span>·</span><span>令牌已开</span></>}
                </div>
              </button>
            })}
          </div>
        )}

        {queue && <div className="tb-queue-strip" style={{ marginTop: 'auto' }}>
          <Typography.Text type="secondary" style={{ fontSize: 11.5, fontWeight: 600 }}>环境队列</Typography.Text>
          <StatusPill tone={queued + running > 0 ? 'running' : 'neutral'}>
            {queued} 排队 · {running} 运行
          </StatusPill>
        </div>}
      </aside>

      <div className="tb-split-main">
        <div className="tb-ide-pane-head">
          <div className="tb-ide-pane-title">
            {workflow ? <>
              <Typography.Text strong style={{ fontSize: 14 }}>{workflow.name}</Typography.Text>
              <span className="tb-rev-chip">r{workflow.revision}</span>
              {ciStats.failStreak >= 2 && <StatusPill tone="failed">连败 {ciStats.failStreak}</StatusPill>}
            </> : <span>CI 工作流与质量门禁</span>}
          </div>

          {workflow && <Space size={6} wrap>
            {canEditScripts && staleTargetsCount > 0 && (
              <Button size="small" icon={<SyncOutlined />} loading={busy} onClick={() => void mutate(async () => {
                await write(`/test-workflows/${workflow.id}/sync-targets`, 'POST', { expected_revision: workflow.revision })
                void message.success('已一键同步全部目标至最新脚本修订')
              })}>同步新修订 ({staleTargetsCount})</Button>
            )}
            <Dropdown.Button
              size="small"
              type="primary"
              icon={<PlayCircleOutlined />}
              loading={busy}
              disabled={!repo.active}
              onClick={() => void dispatchNow()}
              menu={{
                items: [{ key: 'with-git', label: '附带版本标记运行…', onClick: () => { setModalError(undefined); setShowDispatch(true) } }],
              }}
            >
              运行工作流
            </Dropdown.Button>
            <Button size="small" disabled={!repo.active} onClick={() => { setModalError(undefined); setWorkflowEdit(workflow) }}>编辑工作流</Button>
            {workflow.webhook?.url && <>
              {canEditScripts && <Button size="small" icon={<BellOutlined />} loading={busy} onClick={() => void mutate(async () => {
                const res = await write<WebhookDelivery>(`/test-workflows/${workflow.id}/webhook/test`, 'POST', {})
                if (res.status === 'delivered') void message.success(`测试告警已送达（HTTP ${res.http_status ?? 200}）`)
                else void message.warning(`测试告警投递失败：${res.error ?? '请检查目标地址'}`)
              })}>测试告警</Button>}
              <Button size="small" onClick={() => setDeliveriesOpen(true)}>告警记录</Button>
            </>}
          </Space>}
        </div>

        <div className="tb-ide-inspector-body" key={workflowId}>
          {!workflow ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择左侧工作流或点击「一键巡检」自动生成回归工作流" />
          ) : <>
            <div className="tb-meta-grid">
              <div className="tb-meta-cell">
                <span className="tb-meta-label">调度周期</span>
                <span className="tb-meta-val">
                  {formatSchedule(workflow.schedule_interval_seconds)}
                  {workflow.schedule_interval_seconds && workflow.next_run_at
                    ? ` · ${new Date(workflow.next_run_at * 1000).toLocaleTimeString()}` : ''}
                </span>
              </div>
              <div className="tb-meta-cell">
                <span className="tb-meta-label">近期通过率 ({analytics?.completed_count ?? ciStats.completedCount} 批)</span>
                <span className="tb-meta-val">
                  {analytics ? (analytics.pass_rate == null ? '—' : `${Math.round(analytics.pass_rate * 100)}%`) : ciStats.passRate}
                </span>
              </div>
              <div className="tb-meta-cell">
                <span className="tb-meta-label">平均耗时 / P95</span>
                <span className="tb-meta-val">
                  {formatDurationMs(analytics?.average_duration_ms)} / {formatDurationMs(analytics?.p95_duration_ms)}
                </span>
              </div>
              <div className="tb-meta-cell">
                <span className="tb-meta-label">外部 CI 触发令牌</span>
                <span className="tb-meta-val">
                  <Space size={6}>
                    {workflow.trigger_enabled ? <StatusPill tone="passed">已启用</StatusPill> : <StatusPill tone="neutral">未启用</StatusPill>}
                    {canEditScripts && <Button type="link" size="small" style={{ padding: 0, height: 20 }} onClick={() => void mutate(async () => {
                      const issued = await write<{ workflow_id: string; token: string }>(
                        `/test-workflows/${workflow.id}/trigger-token`, 'POST', {},
                      )
                      setIssuedToken({ workflowId: issued.workflow_id, workflowName: workflow.name, token: issued.token })
                    })}>{workflow.trigger_enabled ? '轮换' : '签发'}</Button>}
                  </Space>
                </span>
              </div>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6, marginBottom: 12 }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>绑定脚本：</Typography.Text>
              {workflow.targets.map(target => {
                const file = scripts.find(item => item.script_id === target.script_id)
                const outdated = Boolean(file && file.active && file.script_revision !== target.revision)
                return <StatusPill key={target.script_id + '/' + target.revision} tone={outdated ? 'warn' : 'neutral'} dot={outdated}>
                  {file?.path ?? target.script_id} @ {target.revision}{outdated ? ` → ${file!.script_revision}` : ''}
                </StatusPill>
              })}
            </div>

            {analytics && analytics.trend.length > 0 && (
              <div style={{ marginBottom: 12, padding: '8px 10px', borderRadius: 7, background: '#fafbfc', border: '1px solid var(--tb-border)' }}>
                <div role="img" aria-label="最近批次结果趋势" style={{ display: 'flex', alignItems: 'end', gap: 4, height: 22 }}>
                  {analytics.trend.map(item => <div key={item.batch_id} title={`${item.conclusion} · ${item.batch_id}`}
                    style={{
                      flex: 1, minWidth: 4, height: item.conclusion === 'pending' || item.conclusion === 'reconciling' ? 10 : 20,
                      borderRadius: 3, background: item.conclusion === 'passed' ? '#16a34a'
                        : item.conclusion === 'not_passed' ? '#dc2626'
                          : item.conclusion === 'cancelled' ? '#94a3b8' : '#d97706',
                    }} />)}
                </div>
              </div>
            )}

            <Table rowKey="id" size="small" dataSource={history} scroll={{ x: 680 }} pagination={{ pageSize: 8, hideOnSinglePage: true }}
              locale={{ emptyText: '尚无执行记录，点击右上角「运行工作流」一键触发执行' }}
              columns={[
                { title: '批次', render: (_, row) => <Button type="link" size="small" style={{ paddingInline: 0 }} onClick={() => onOpenRun(row.id)}><span className="tb-rev-chip">{row.id.slice(0, 10)}</span></Button> },
                {
                  title: '状态', render: (_, row) => <StatusPill tone={row.cancelling ? 'warn' : statusPillTone(row.conclusion)}>
                    {row.cancelling ? '取消中' : conclusions[row.conclusion]?.label ?? row.conclusion}
                  </StatusPill>,
                },
                {
                  title: '来源', render: (_, row) => <Space size={4} wrap>
                    {row.source?.trigger === 'schedule' ? <StatusPill tone="neutral" dot={false}>定时巡检</StatusPill>
                      : row.source?.trigger === 'token' ? <StatusPill tone="running" dot={false}>CI 令牌</StatusPill>
                        : <StatusPill tone="neutral" dot={false}>手动 / MCP</StatusPill>}
                    {row.source?.ref && <span style={{ fontSize: 12 }}>{row.source.ref.replace('refs/heads/', '')}</span>}
                  </Space>,
                },
                { title: '耗时', width: 82, render: (_, row) => formatDurationMs(row.duration_ms) },
                { title: '提交时间', render: (_, row) => new Date(row.created_at * 1000).toLocaleString() },
                {
                  title: '操作', render: (_, row) => <Space size={4}>
                    {row.cancellable && <Button size="small" danger disabled={busy} onClick={() => void mutate(async () => {
                      await write('/test-workflows/' + workflow.id + '/runs/' + row.id + '/cancel', 'POST', {})
                    })}>取消</Button>}
                    <Button size="small" disabled={busy || !repo.active || ['pending', 'reconciling'].includes(row.conclusion)}
                      onClick={() => void rerun(row.id, 'all')}>重跑</Button>
                    {['not_passed', 'cancelled'].includes(row.conclusion) && <Button size="small" disabled={busy || !repo.active}
                      onClick={() => void rerun(row.id, 'unsuccessful')}>重跑失败</Button>}
                  </Space>,
                },
              ]} />
          </>}
        </div>
      </div>
    </div>}

    {/* ── Modals (Zero-Input Pre-populated) ────────────────────────── */}
    <Modal className="environment-form-modal" title={edit === 'edit' ? '仓库设置' : '初始化仓库'} open={Boolean(edit)} destroyOnHidden
      onCancel={() => { setEdit(undefined); setModalError(undefined) }} footer={null}>
      {edit === 'edit' && repo && <Descriptions size="small" column={1} style={{ marginBottom: 12 }} items={[
        { key: 'id', label: '仓库 ID', children: <Typography.Text copyable>{repo.id}</Typography.Text> },
        { key: 'slug', label: '仓库标识', children: repo.slug },
      ]} />}
      <Form<RepositoryForm> disabled={edit === 'edit' && !canEditScripts} layout="vertical"
        initialValues={edit === 'edit' ? repo : { active: true, environment_id: environmentId, slug: 'default', name: `${environmentName ?? '默认'} 测试仓库` }}
        onFinish={values => void mutate(async () => {
          if (edit === 'edit' && !canEditScripts) return
          const name = values.name.trim()
          const saved = edit === 'edit' && repo
            ? await write<Repository>(repoPath, 'PUT', { name, expected_revision: repo.revision, active: values.active })
            : await write<Repository>(root, 'POST', { name, environment_id: values.environment_id, slug: values.slug })
          if (saved.id !== repoId) changeRepository(saved.id)
          setEdit(undefined)
        }, setModalError)}>
        {edit === 'new' && <>
          <Form.Item name="environment_id" label="环境" rules={[{ required: true }]}>
            <Select options={environments.map(item => ({ value: item.id, label: item.name }))} />
          </Form.Item>
          <Form.Item name="slug" label="仓库标识" rules={[{ required: true, pattern: /^[a-z0-9][a-z0-9_-]{0,79}$/ }]}><Input /></Form.Item>
        </>}
        <Form.Item name="name" label="仓库名称" rules={[{ required: true, whitespace: true }]}><Input maxLength={120} /></Form.Item>
        {edit === 'edit' && <Form.Item name="active" valuePropName="checked"><Checkbox>允许提交新运行</Checkbox></Form.Item>}
        {modalError && <Alert type="error" message={modalError} showIcon style={{ marginBottom: 12 }} />}
        {(edit === 'new' || canEditScripts) && <Button type="primary" htmlType="submit" loading={busy}>保存</Button>}
      </Form>
    </Modal>

    <Modal className="environment-form-modal" title={editingWorkflow ? '编辑工作流' : '新建工作流（已自动全选可用脚本）'} open={Boolean(workflowEdit)} destroyOnHidden
      onCancel={() => { setWorkflowEdit(undefined); setModalError(undefined) }} footer={null} width={640}>
      <Form<{
        name: string; targetKeys: string[]; scheduleSeconds: number
        fail_fast?: boolean; max_retries?: number; timeout_seconds?: number | null
        webhook_url?: string; webhook_kind?: 'webhook' | 'wecom' | 'feishu' | 'dingtalk'; webhook_secret_ref?: string
      }>
        form={workflowForm}
        layout="vertical"
        initialValues={editingWorkflow
          ? {
            name: editingWorkflow.name,
            targetKeys: editingWorkflow.targets.map(targetKey),
            scheduleSeconds: editingWorkflow.schedule_interval_seconds ?? 0,
            fail_fast: editingWorkflow.fail_fast ?? false,
            max_retries: editingWorkflow.max_retries ?? 0,
            timeout_seconds: editingWorkflow.timeout_seconds ?? undefined,
            webhook_url: editingWorkflow.webhook?.url ?? '',
            webhook_kind: editingWorkflow.webhook?.kind ?? 'webhook',
            webhook_secret_ref: editingWorkflow.webhook?.secret_ref ?? '',
          }
          : {
            name: `${environmentName ?? repo?.environment_id ?? '环境'} 自动化巡检${workflows.length ? ` #${workflows.length + 1}` : ''}`,
            targetKeys: Array.from(targetOptions.keys()).slice(0, 32),
            scheduleSeconds: 86400,
            fail_fast: false,
            max_retries: 0,
            webhook_kind: 'webhook',
          }}
        onFinish={values => void mutate(async () => {
          const targets = values.targetKeys.map(key => targetOptions.get(key))
          const schedule_interval_seconds = values.scheduleSeconds > 0 ? values.scheduleSeconds : null
          const webhookUrl = values.webhook_url?.trim()
          const webhook = webhookUrl ? {
            url: webhookUrl,
            kind: values.webhook_kind ?? detectWebhookKind(webhookUrl) ?? 'webhook',
            secret_ref: values.webhook_secret_ref?.trim() || null,
          } : null
          const definition = {
            name: values.name.trim(),
            targets,
            schedule_interval_seconds,
            fail_fast: Boolean(values.fail_fast),
            max_retries: values.max_retries ?? 0,
            timeout_seconds: values.timeout_seconds || null,
            webhook,
          }
          const saved = editingWorkflow
            ? await write<Workflow>('/test-workflows/' + editingWorkflow.id, 'PUT', {
              ...definition, expected_revision: editingWorkflow.revision,
            })
            : await withRequestId<Workflow>(repoPath + '/workflows', definition)
          if (saved.id !== workflowId) setHistory([])
          setWorkflowId(saved.id)
          setWorkflowEdit(undefined)
        }, setModalError)}>
        <Form.Item name="name" label="工作流名称" rules={[{ required: true, whitespace: true }]}><Input maxLength={120} /></Form.Item>
        <Form.Item name="targetKeys" label="测试脚本（默认已全选当前可用脚本）" rules={[{ required: true, type: 'array', min: 1, max: 32 }]}>
          <Select mode="multiple" optionFilterProp="label" maxCount={32} placeholder="按脚本路径搜索任务" options={Array.from(targetOptions, ([value, target]) => ({
            value, label: (scripts.find(item => item.script_id === target.script_id)?.path ?? target.script_id) + ' @ ' + target.revision,
          }))} />
        </Form.Item>
        <Form.Item name="scheduleSeconds" label="原生定时巡检">
          <Select options={(() => {
            const cur = editingWorkflow?.schedule_interval_seconds
            if (cur && !schedulePresets.some(p => p.value === cur)) {
              return [...schedulePresets, { value: cur, label: formatSchedule(cur) }]
            }
            return schedulePresets
          })()} />
        </Form.Item>
        <details className="tb-form-details" open={Boolean(editingWorkflow?.webhook?.url) || undefined}>
          <summary>高级策略与告警通知（粘贴企微/飞书/钉钉地址自动识别通道）</summary>
          <Space wrap size="middle">
            <Form.Item name="max_retries" label="瞬态失败重试次数"><InputNumber min={0} max={2} /></Form.Item>
            <Form.Item name="timeout_seconds" label="单任务超时（秒）"><InputNumber min={10} max={1800} placeholder="默认" /></Form.Item>
            <Form.Item name="fail_fast" label=" " valuePropName="checked"><Checkbox>快速阻断 (Fail-Fast)</Checkbox></Form.Item>
          </Space>
          <Form.Item name="webhook_url" label="告警 Webhook 地址（HTTPS，可选）">
            <Input
              placeholder="粘贴企业微信 / 飞书 / 钉钉机器人地址自动识别通道…"
              maxLength={500}
              onChange={e => {
                const detected = detectWebhookKind(e.target.value)
                if (detected) workflowForm.setFieldValue('webhook_kind', detected)
              }}
            />
          </Form.Item>
          <div className="tb-form-grid">
            <Form.Item name="webhook_kind" label="通知通道格式">
              <Select options={[
                { value: 'webhook', label: '通用 JSON Webhook' },
                { value: 'wecom', label: '企业微信' },
                { value: 'feishu', label: '飞书' },
                { value: 'dingtalk', label: '钉钉' },
              ]} />
            </Form.Item>
            <Form.Item name="webhook_secret_ref" label="签名密钥环境变量名（可选）">
              <Input placeholder="如 DYBOT_WECOM_HMAC_SECRET" maxLength={128} />
            </Form.Item>
          </div>
        </details>
        {modalError && <Alert type="error" message={modalError} showIcon style={{ marginBottom: 12 }} />}
        <Button type="primary" htmlType="submit" loading={busy}>保存工作流</Button>
      </Form>
    </Modal>

    <Modal className="environment-form-modal" title={`告警投递记录 · ${workflow?.name ?? ''}`} open={deliveriesOpen}
      onCancel={() => setDeliveriesOpen(false)} footer={null} width={760}>
      <Table<WebhookDelivery> rowKey="id" size="small" loading={deliveriesLoading} dataSource={deliveries}
        pagination={{ pageSize: 10, hideOnSinglePage: true }} locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无告警投递记录" /> }} columns={[
          {
            title: '事件', dataIndex: 'event', render: v => (
              <StatusPill tone={v === 'workflow_recovered' ? 'passed' : v === 'workflow_reconciling' ? 'warn' : v === 'workflow_test' ? 'running' : 'failed'} dot={false}>
                {v === 'workflow_failed' ? '批次未通过' : v === 'workflow_recovered' ? '恢复通过' : v === 'workflow_reconciling' ? '待人工对账' : '连通性测试'}
              </StatusPill>
            ),
          },
          { title: '通道', dataIndex: 'webhook_kind' },
          {
            title: '状态', key: 'status', render: (_, r) => r.status === 'delivered'
              ? <StatusPill tone="passed">已送达 ({r.http_status ?? 200})</StatusPill>
              : <StatusPill tone="failed">失败 ({r.error ?? r.http_status ?? 'error'})</StatusPill>,
          },
          { title: '尝试次数', dataIndex: 'attempts', width: 84 },
          { title: '时间', dataIndex: 'created_at', render: v => new Date(v * 1000).toLocaleString('zh-CN') },
        ]} />
    </Modal>

    <Modal className="environment-form-modal" title={`CI 触发令牌 · ${issuedToken?.workflowName ?? ''}`} open={Boolean(issuedToken)}
      onCancel={() => setIssuedToken(undefined)} footer={null} width={720}>
      {issuedToken && <Space direction="vertical" size="small" style={{ width: '100%' }}>
        <Alert type="warning" showIcon message="请立即复制并妥善保存此令牌；服务端仅存储 SHA-256 摘要，关闭窗口后不再明文显示。" />
        <Descriptions size="small" column={1} bordered items={[
          { key: 'token', label: 'Bearer 令牌', children: <Typography.Text code copyable>{issuedToken.token}</Typography.Text> },
          {
            key: 'cli', label: '本地发布脚本一键触发', children: <pre style={{ margin: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{
              `DYBOT_CI_TOKEN='${issuedToken.token}' uv run --locked python -m dybot.testbot.admin trigger-workflow \\\n  ${window.location.origin} ${issuedToken.workflowId} DYBOT_CI_TOKEN --ref refs/heads/main --reason deploy-gate`
            }</pre>,
          },
        ]} />
      </Space>}
    </Modal>

    <Modal className="environment-form-modal" title="附带版本标记运行工作流" open={showDispatch} destroyOnHidden
      onCancel={() => { setShowDispatch(false); setModalError(undefined) }} footer={null}>
      <Form<DispatchForm> layout="vertical" onFinish={values => void dispatchNow(values)}>
        <Form.Item name="ref" label="Git 分支或标签（可选）"><Input placeholder="如 refs/heads/main" maxLength={240} /></Form.Item>
        <Form.Item name="commit_sha" label="提交 SHA（可选）"
          rules={[{ pattern: /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/ }]}><Input maxLength={64} /></Form.Item>
        {modalError && <Alert type="error" message={modalError} showIcon style={{ marginBottom: 12 }} />}
        <Button type="primary" htmlType="submit" loading={busy}>立即运行</Button>
      </Form>
    </Modal>

    <Modal className="environment-form-modal" title="新建自动化脚本（选定用例自动生成路径与代码）" open={newScriptOpen} destroyOnHidden footer={null}
      width={820} onCancel={() => { if (!busy) { setNewScriptOpen(false); setPrefillCaseIds(undefined); setModalError(undefined) } }}>
      <Form<ScriptForm> form={scriptForm} layout="vertical"
        onFinish={values => void mutate(async () => {
          const cases = repositoryCases?.filter(item => values.caseIds?.includes(item.id))
            .map(item => ({ case_id: item.id, revision: item.revision })) ?? []
          await write(repoPath + '/script', 'PUT', {
            path: values.path.trim(),
            content: values.content,
            expected_revision: 0,
            cases,
          })
          setNewScriptOpen(false)
          setSelectedPath(values.path.trim())
        }, setModalError)}>
        <Form.Item name="caseIds" label="关联业务用例（选择后自动生成对应路径与 pytest E2E 脚手架）">
          <Select
            mode="multiple"
            allowClear
            placeholder="点击选择关联用例（留空则作为独立离线 pytest 脚本执行）"
            loading={!repositoryCases && !error}
            options={repositoryCases?.map(item => ({
              value: item.id, label: `${item.id} · ${item.module} · ${item.role} · r${item.revision}`,
            }))}
            onChange={(ids: string[]) => {
              const gen = buildGeneratedScript(ids, repositoryCases ?? [], scripts.length)
              if (!scriptForm.isFieldTouched('path')) scriptForm.setFieldValue('path', gen.path)
              if (!scriptForm.isFieldTouched('content')) scriptForm.setFieldValue('content', gen.content)
            }}
          />
        </Form.Item>
        <Form.Item name="path" label="脚本路径（已自动生成）" rules={[{ required: true }, {
          pattern: /^[A-Za-z0-9_./-]+\.(py|json)$/, message: '请输入以 .py 或 .json 结尾的相对路径。',
        }]}><Input maxLength={240} placeholder="tests/test_example.py" /></Form.Item>
        <Form.Item name="content" label="脚本源码" rules={[{ required: true }]}>
          <Input.TextArea
            autoSize={{ minRows: 12, maxRows: 22 }}
            maxLength={262144}
            spellCheck={false}
            style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace', fontSize: 12.5 }}
          />
        </Form.Item>
        {modalError && <Alert type="error" message={modalError} showIcon style={{ marginBottom: 12 }} />}
        <Button type="primary" htmlType="submit" loading={busy}>保存脚本</Button>
      </Form>
    </Modal>
  </>
}
