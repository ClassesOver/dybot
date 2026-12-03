import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert, App, AutoComplete, Badge, Button, Card, Descriptions, Dropdown, Empty, Form, Input, Modal, Popconfirm, Segmented,
  Select, Space, Spin, Table, Tabs, Tooltip, Typography,
} from 'antd'
import type { InputRef } from 'antd'
import {
  CopyOutlined, FileTextOutlined, FolderOpenOutlined, FolderOutlined, PlayCircleOutlined,
  PlusOutlined, SearchOutlined, ThunderboltOutlined,
} from '@ant-design/icons'
import type { TestbotApiRequest } from '../run-artifacts'
import { CodeChip } from '../workbench-ui'
import {
  CoverageBar, StatusPill, displayTestValue, statusPillTone,
  type CaseContext, type CaseHistory, type CaseReferences, type Environment, type Session, type TestCase,
  type TestTarget,
} from './types'

const COMMON_ODOO_MODULES = ['sale', 'purchase', 'stock', 'account', 'mrp', 'crm', 'hr']

const STEP_TEMPLATES: { label: string; preconditions: string; steps: string; expected: string }[] = [
  {
    label: '单据新建与确认',
    preconditions: '主数据（客户/供应商/产品）已就绪，当前角色具备业务菜单权限',
    steps: '1. 进入对应业务模块列表页并新建业务单据\n2. 选择往来单位并添加明细行与数量单价\n3. 点击确认/提交按钮完成单据生效',
    expected: '单据状态切换为已确认生效，单据编号与合计金额计算正确',
  },
  {
    label: '审批流转验证',
    preconditions: '审批流程已发布生效，单据满足触发审批条件',
    steps: '1. 创建并提交触发审批阈值的业务单据\n2. 校验单据进入待审批状态且生成对应审批待办\n3. 执行审批通过动作并核对最终单据状态',
    expected: '审批节点流转符合预期，终审通过后业务单据自动生效',
  },
  {
    label: '出入库与账务核对',
    preconditions: '上游业务单据已确认并生成关联调拨或结算单',
    steps: '1. 打开关联库存调拨单或应收应付结算单\n2. 校验来源单号、产品数量及目标库位/科目\n3. 完成验证过账动作',
    expected: '库存移动或会计凭证状态为已过账，数据与上游单据一致',
  },
]

function computeNextCaseId(moduleName: string | undefined, rows: TestCase[]): string {
  const cleanMod = (moduleName || 'case').trim().toUpperCase().replace(/[^A-Z0-9]+/g, '') || 'CASE'
  const prefix = cleanMod.slice(0, 12)
  const regex = new RegExp(`^${prefix}-(\\d+)$`, 'i')
  let maxNum = 0
  for (const row of rows) {
    const match = row.id.match(regex)
    if (match) maxNum = Math.max(maxNum, Number(match[1]))
  }
  return `${prefix}-${String(maxNum + 1).padStart(3, '0')}`
}

function buildAutoE2EScript(testCase: TestCase): { path: string; content: string } {
  const slug = testCase.id.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '') || 'case'
  const stepComments = (testCase.steps ?? '')
    .split(/\r?\n/)
    .map(l => l.trim())
    .filter(Boolean)
    .map(l => `    # Step: ${l}`)
    .join('\n')
  return {
    path: `tests/test_${slug}.py`,
    content: [
      'import pytest',
      '',
      '',
      `@pytest.mark.case(${JSON.stringify(testCase.id)})`,
      `def test_${slug}(e2e_case, odoo_page, odoo_rpc):`,
      `    """${(testCase.expected || testCase.id).replace(/"/g, "'")}"""`,
      stepComments || '    # TODO: implement the business operation and assertions',
      '    uid, execute = odoo_rpc(role=e2e_case.role)',
      '    assert uid is not None',
      '    pytest.fail("脚本模板尚未实现业务操作和断言")',
      '',
    ].join('\n'),
  }
}

function parseStepLines(raw: string): string[] {
  const lines = raw
    .split(/\r?\n/)
    .map(line => line.trim().replace(/^\d+[.)、．]\s*/, ''))
    .filter(Boolean)
  return lines.length > 0 ? lines : [raw]
}

export function CaseLibraryView({
  session, environments, environmentId, onEnvironmentChange, rows, busy, error, onReload, request,
  onRunNow, onStageScript, onCreateScriptForCase, initialModule, initialFilter,
  onManageScripts, onOpenScript,
}: {
  session: Session
  environments: Environment[]
  environmentId?: string
  onEnvironmentChange: (id: string) => void
  rows: TestCase[]
  busy: boolean
  error?: string
  onReload: (id: string, file?: File) => void
  request: TestbotApiRequest
  onRunNow?: (target: TestTarget) => void
  onStageScript: (target: TestTarget) => void
  onCreateScriptForCase?: (caseId: string, scriptIds: string[]) => void
  onManageScripts?: (scriptIds: string[]) => void
  onOpenScript?: (target: {
    repository_id: string; path: string; revision: number; case_id: string; script_ids: string[]
  }) => void
  initialModule: string
  initialFilter: 'all' | 'ready' | 'needs_expectations'
}) {
  const { message } = App.useApp()
  const [selectedModule, setSelectedModule] = useState(initialModule)
  const [statusFilter, setStatusFilter] = useState<'all' | 'ready' | 'needs_expectations'>(initialFilter)
  const [showDeleted, setShowDeleted] = useState(false)
  const [deletedRows, setDeletedRows] = useState<TestCase[]>()
  const [keyword, setKeyword] = useState('')
  const [activeCaseId, setActiveCaseId] = useState<string>()
  const [loadedContext, setContext] = useState<CaseContext>()
  const [contextLoading, setContextLoading] = useState(false)
  const [history, setHistory] = useState<CaseHistory>()
  const [historyLoading, setHistoryLoading] = useState(false)
  const [references, setReferences] = useState<CaseReferences>()
  const [referencesLoading, setReferencesLoading] = useState(false)
  const [historyNonce, setHistoryNonce] = useState(0)
  const [restoringRev, setRestoringRev] = useState<number>()
  const [caseEditor, setCaseEditor] = useState<Omit<TestCase, 'status'>>()
  const [caseForm] = Form.useForm()
  const [registeredRoles, setRegisteredRoles] = useState<string[]>([])
  const [savingCase, setSavingCase] = useState(false)
  const [generatingScript, setGeneratingScript] = useState(false)
  const [saveCaseError, setSaveCaseError] = useState<string>()
  const [detailTab, setDetailTab] = useState('spec')
  const searchInputRef = useRef<InputRef>(null)
  const workbookInput = useRef<HTMLInputElement>(null)

  useEffect(() => { setSelectedModule(initialModule) }, [initialModule])
  useEffect(() => { setStatusFilter(initialFilter) }, [initialFilter])

  useEffect(() => {
    if (!caseEditor || !environmentId) return
    const controller = new AbortController()
    setRegisteredRoles([])
    request<{ role: string }[]>(`/environments/${encodeURIComponent(environmentId)}/test-roles`, { signal: controller.signal })
      .then(items => {
        if (controller.signal.aborted) return
        setRegisteredRoles(items.map(item => item.role))
        if (caseEditor.revision === 0 && items.length === 1 && !caseForm.isFieldTouched('role')) {
          caseForm.setFieldValue('role', items[0].role)
        }
      })
      .catch(() => { /* 目录暂不可用时仍可从历史角色选择或手动填写。 */ })
    return () => controller.abort()
  }, [caseEditor, caseForm, environmentId, request])

  useEffect(() => {
    if (!showDeleted || !environmentId) {
      setDeletedRows(undefined)
      return
    }
    const controller = new AbortController()
    request<TestCase[]>(
      `/environments/${encodeURIComponent(environmentId)}/test-cases?include_deleted=true`,
      { signal: controller.signal },
    ).then(result => {
      if (!controller.signal.aborted) setDeletedRows(result)
    }).catch(() => {
      if (!controller.signal.aborted) setDeletedRows(undefined)
    })
    return () => controller.abort()
  }, [environmentId, historyNonce, request, rows, showDeleted])

  const displayRows = showDeleted && deletedRows ? deletedRows : rows

  const moduleFolders = useMemo(() => {
    const map = new Map<string, { total: number; ready: number }>()
    for (const item of rows) {
      if (item.deleted || !item.module) continue
      const bucket = map.get(item.module) ?? { total: 0, ready: 0 }
      bucket.total += 1
      if (item.status === 'ready') bucket.ready += 1
      map.set(item.module, bucket)
    }
    return Array.from(map.entries()).sort(([a], [b]) => a.localeCompare(b))
  }, [rows])

  const filtered = useMemo(() => displayRows.filter(item => {
    if (selectedModule !== 'ALL' && item.module !== selectedModule) return false
    if (!item.deleted && statusFilter !== 'all' && item.status !== statusFilter) return false
    if (item.deleted && statusFilter !== 'all') return false
    if (keyword.trim()) {
      const q = keyword.trim().toLowerCase()
      return item.id.toLowerCase().includes(q) || (item.module ?? '').toLowerCase().includes(q)
        || (item.role ?? '').toLowerCase().includes(q) || (item.steps ?? '').toLowerCase().includes(q)
    }
    return true
  }), [displayRows, keyword, selectedModule, statusFilter])

  const activeCase = useMemo(
    () => filtered.find(item => item.id === activeCaseId) ?? filtered[0],
    [activeCaseId, filtered],
  )
  const context = loadedContext && loadedContext.environment.id === environmentId
    && loadedContext.case.id === activeCase?.id && loadedContext.case.revision === activeCase.revision
    ? loadedContext : undefined
  const assertions = context?.case.assertions ?? activeCase?.assertions

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (caseEditor) return
      const target = event.target as HTMLElement | null
      const inInput = target && (target.matches('input, textarea, select') || target.isContentEditable)
      if (event.key === '/' && !inInput && !event.metaKey && !event.ctrlKey) {
        event.preventDefault()
        searchInputRef.current?.focus()
        return
      }
      if (inInput || filtered.length === 0) return
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault()
        const idx = filtered.findIndex(item => item.id === activeCase?.id)
        const nextIdx = event.key === 'ArrowDown'
          ? (idx + 1) % filtered.length
          : (idx - 1 + filtered.length) % filtered.length
        setActiveCaseId(filtered[nextIdx]?.id)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [activeCase?.id, caseEditor, filtered])

  useEffect(() => {
    if (!environmentId || !activeCase) {
      setContext(undefined)
      setHistory(undefined)
      setReferences(undefined)
      return
    }
    const controller = new AbortController()
    const baseCasePath = `/environments/${encodeURIComponent(environmentId)}/test-cases/${encodeURIComponent(activeCase.id)}`
    setHistory(undefined)
    setReferences(undefined)
    setReferencesLoading(true)
    setHistoryLoading(true)
    request<CaseHistory>(`${baseCasePath}/history?limit=20`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setHistory(result) })
      .catch(() => { if (!controller.signal.aborted) setHistory(undefined) })
      .finally(() => { if (!controller.signal.aborted) setHistoryLoading(false) })

    request<CaseReferences>(`${baseCasePath}/references`, { signal: controller.signal })
      .then(result => {
        if (!controller.signal.aborted) {
          setReferences(result)
          setReferencesLoading(false)
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setReferencesLoading(false)
      })

    if (activeCase.deleted) {
      setContext(undefined)
      setContextLoading(false)
      return () => controller.abort()
    }
    setContextLoading(true)
    request<CaseContext>(`${baseCasePath}/${activeCase.revision}/context`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setContext(result) })
      .catch(() => { if (!controller.signal.aborted) setContext(undefined) })
      .finally(() => { if (!controller.signal.aborted) setContextLoading(false) })
    return () => controller.abort()
  }, [activeCase, environmentId, historyNonce, request])

  const readyTotal = rows.filter(item => item.status === 'ready').length
  const exportHref = useMemo(() => {
    if (!environmentId) return undefined
    const params = new URLSearchParams()
    if (selectedModule !== 'ALL') params.set('module', selectedModule)
    if (statusFilter !== 'all') params.set('status', statusFilter)
    if (keyword.trim()) params.set('q', keyword.trim())
    const query = params.toString()
    return `/api/environments/${encodeURIComponent(environmentId)}/test-cases/export${query ? `?${query}` : ''}`
  }, [environmentId, keyword, selectedModule, statusFilter])

  const staleRefCount = references?.scripts.filter(item => item.stale).length ?? 0
  const knownRoles = useMemo(
    () => Array.from(new Set([...registeredRoles, ...rows.flatMap(item => item.role ? [item.role] : [])]))
      .map(value => ({ value, label: `${value} · ${registeredRoles.includes(value) ? '已登记' : '历史用例'}` })),
    [registeredRoles, rows],
  )
  const knownModules = useMemo(
    () => Array.from(new Set(rows.map(item => item.module).filter((m): m is string => Boolean(m)))).sort(),
    [rows],
  )

  const refCount = (references?.scripts.length ?? 0) + (references?.workflows.length ?? 0)
  const caseScriptIds = Array.from(new Set([
    ...(references?.scripts.map(item => item.script_id) ?? []),
    ...(context?.scripts.map(item => item.script_id) ?? []),
  ]))

  function newCase() {
    setSaveCaseError(undefined)
    const defaultMod = selectedModule !== 'ALL' ? selectedModule : (knownModules[0] ?? 'sale')
    setCaseEditor({
      id: computeNextCaseId(defaultMod, rows),
      revision: 0,
      module: defaultMod,
      role: registeredRoles[0] ?? 'default',
    })
  }

  async function autoGenerateBoundScript(targetCase: TestCase) {
    if (!environmentId) return
    setGeneratingScript(true)
    try {
      const repo = await request<{ id: string }>(`/environments/${encodeURIComponent(environmentId)}/test-repository`)
      const { path, content } = buildAutoE2EScript(targetCase)
      await request(`/test-repositories/${encodeURIComponent(repo.id)}/script`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify({
          path,
          content,
          expected_revision: 0,
          cases: [{ case_id: targetCase.id, revision: targetCase.revision }],
        }),
      })
      setHistoryNonce(n => n + 1)
      void message.success(`已生成脚本模板并绑定用例：${path}。请补充业务操作和断言后再运行。`)
    } catch (cause) {
      const msg = (cause as Error).message
      // If script path already exists at revision > 0, jump to script editor prefilled for this case
      if (msg.includes('revision') && onCreateScriptForCase) {
        onCreateScriptForCase(targetCase.id, caseScriptIds)
      } else {
        void message.error(msg)
      }
    } finally {
      setGeneratingScript(false)
    }
  }

  return <>
    {error && <Alert type="error" showIcon message={error} style={{ margin: 0, borderRadius: 0 }} />}

    <div className="tb-ide-frame" role="region" aria-label="业务用例">
      <input ref={workbookInput} hidden type="file" aria-label="导入用例 Excel" accept=".xlsx" disabled={!environmentId || busy}
        onChange={event => {
          const file = event.currentTarget.files?.[0]
          event.currentTarget.value = ''
          if (environmentId && file) onReload(environmentId, file)
        }} />

      <div className="tb-ide-body">
        {/* Pane 1: Module Explorer Rail + Primary Actions */}
        <aside className="tb-ide-rail" aria-label="模块目录">
          <div style={{ display: 'flex', gap: 6, marginBottom: 10 }}>
            <Button type="primary" size="small" block icon={<PlusOutlined />} disabled={!environmentId || busy}
              onClick={newCase}>新建用例</Button>
            <Dropdown trigger={['click']} menu={{ items: [
              { key: 'import', label: '导入 Excel 工作簿…', disabled: !environmentId || busy, onClick: () => workbookInput.current?.click() },
              { key: 'export', disabled: !exportHref, label: <a href={exportHref}>导出当前 Excel</a> },
              { key: 'template', label: <a href="/api/test-cases/template">下载 Excel 模板</a> },
              { type: 'divider' },
              { key: 'deleted', disabled: !environmentId || busy, label: showDeleted ? '隐藏已删除用例' : '显示已删除用例',
                onClick: () => { setShowDeleted(!showDeleted); if (!showDeleted) setStatusFilter('all') } },
            ] }}><Button size="small">Excel</Button></Dropdown>
          </div>
          <div className="tb-ide-rail-title">模块目录</div>
          {!environmentId ? <Typography.Text type="secondary" style={{ padding: '4px 8px', fontSize: 12 }}>请先选择环境</Typography.Text> : (
            <div className="tb-folder-list">
              <button type="button" className={`tb-folder-item${selectedModule === 'ALL' ? ' is-active' : ''}`}
                onClick={() => setSelectedModule('ALL')}>
                <div className="tb-folder-row">
                  <span>{selectedModule === 'ALL' ? <FolderOpenOutlined /> : <FolderOutlined />} 全部模块</span>
                  <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>{rows.length}</Typography.Text>
                </div>
              </button>
              {moduleFolders.map(([mod, stat]) => (
                <button type="button" key={mod}
                  className={`tb-folder-item${selectedModule === mod ? ' is-active' : ''}`}
                  onClick={() => setSelectedModule(mod)}>
                  <div className="tb-folder-row">
                    <span>{selectedModule === mod ? <FolderOpenOutlined /> : <FolderOutlined />} {mod}</span>
                    <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>{stat.ready}/{stat.total}</Typography.Text>
                  </div>
                  <CoverageBar compact passed={stat.ready} failed={0} unverified={stat.total - stat.ready} pending={0}
                    description={`已就绪 ${stat.ready} · 待补断言 ${stat.total - stat.ready}`} />
                </button>
              ))}
            </div>
          )}
        </aside>

        {/* Pane 2: Integrated Search + Filter + Interactive Case List */}
        <div className="tb-ide-list">
          <div className="tb-ide-pane-head" style={{ gap: 6 }}>
            <Input ref={searchInputRef} size="small" allowClear
              prefix={<SearchOutlined style={{ color: '#94a3b8' }} />}
              suffix={!keyword ? <kbd className="tb-kbd">/</kbd> : undefined}
              placeholder="搜索 ID / 模块 / 角色 / 步骤" value={keyword}
              onChange={e => setKeyword(e.target.value)} style={{ flex: 1, minWidth: 140 }} />
            <Segmented size="small" value={statusFilter}
              onChange={val => setStatusFilter(val as 'all' | 'ready' | 'needs_expectations')}
              options={[
                { value: 'all', label: `全部 ${displayRows.length}` },
                { value: 'ready', label: `就绪 ${readyTotal}` },
                { value: 'needs_expectations', label: `待补 ${rows.filter(item => item.status === 'needs_expectations').length}` },
              ]} />
          </div>
          {environmentId && <select className="tb-module-picker" aria-label="筛选业务模块" value={selectedModule}
            onChange={event => setSelectedModule(event.target.value)}>
            <option value="ALL">全部模块</option>
            {moduleFolders.map(([mod, stat]) => <option key={mod} value={mod}>{mod}（{stat.ready}/{stat.total} 就绪）</option>)}
          </select>}
          <Spin spinning={busy}>
            {filtered.length === 0 ? (
              <div style={{ padding: '48px 16px' }}>
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={keyword || statusFilter !== 'all' ? '没有匹配的业务用例' : '当前模块暂无业务用例'}>
                  {!keyword && environmentId && <Button size="small" type="primary" icon={<PlusOutlined />} onClick={newCase}>
                    新建首条用例
                  </Button>}
                </Empty>
              </div>
            ) : (
              <div className="tb-case-list" role="listbox" aria-label="业务用例列表">
                {filtered.map(row => {
                  const isActive = row.id === activeCase?.id
                  const label = row.status === 'ready' ? '已就绪' : row.status === 'deleted' ? '已删除' : '待补充'
                  return <button
                    key={row.id}
                    type="button"
                    role="option"
                    aria-selected={isActive}
                    className={`tb-case-row${isActive ? ' is-active' : ''}`}
                    onClick={() => setActiveCaseId(row.id)}
                  >
                    <div className="tb-case-row-top">
                      <div className="tb-case-row-id">
                        <strong>{row.id}</strong>
                        <span className="tb-rev-chip">r{row.revision}</span>
                      </div>
                      <StatusPill tone={statusPillTone(row.status)}>{label}</StatusPill>
                    </div>
                    <div className="tb-case-row-preview">
                      {row.steps ? row.steps.replace(/\s+/g, ' ').trim() : '暂无测试步骤描述'}
                    </div>
                    <div className="tb-case-row-foot">
                      <span>{row.module || '未分模块'}</span>
                      <span>·</span>
                      <span>{row.role || 'default'}</span>
                    </div>
                  </button>
                })}
              </div>
            )}
          </Spin>
        </div>

        {/* Pane 3: Tabbed Case Inspector with 1-Click Auto-Script & Run */}
        <div className="tb-ide-inspector">
          <div className="tb-ide-pane-head">
            <div className="tb-ide-pane-title">
              {activeCase ? <>
                <Typography.Text strong style={{ fontSize: 14 }}>{activeCase.id}</Typography.Text>
                <span className="tb-rev-chip">r{activeCase.revision}</span>
                <StatusPill tone={statusPillTone(activeCase.deleted ? 'deleted' : activeCase.status)}>
                  {activeCase.deleted ? '已删除' : activeCase.status === 'ready' ? '已就绪' : '待补充'}
                </StatusPill>
                <Tooltip title="复制用例 ID">
                  <Button size="small" type="text" icon={<CopyOutlined />} onClick={() => {
                    void navigator.clipboard?.writeText(activeCase.id)
                    void message.success(`已复制 ${activeCase.id}`)
                  }} />
                </Tooltip>
              </> : <span>用例检视</span>}
            </div>
            {activeCase && environmentId && !activeCase.deleted && <Space size={6} wrap>
              {context?.scripts.length === 1 && context.scripts[0].active ? (
                onRunNow && <Button size="small" type="primary" icon={<PlayCircleOutlined />}
                  onClick={() => onRunNow({
                    environment_id: environmentId,
                    script_id: context.scripts[0].script_id,
                    revision: context.scripts[0].revision,
                  })}>
                  立即运行
                </Button>
              ) : (
                activeCase.status === 'ready' && <Button size="small" type="primary" ghost icon={<ThunderboltOutlined />}
                  loading={generatingScript}
                  onClick={() => void autoGenerateBoundScript(activeCase)}>
                  生成脚本模板
                </Button>
              )}
              <Button size="small" onClick={() => {
                setSaveCaseError(undefined)
                setCaseEditor(activeCase)
              }}>编辑</Button>
              <Popconfirm title="删除当前用例？"
                description="历史修订和运行记录仍可查阅。只绑定此用例的脚本会归档，同时绑定其他用例的脚本会保留。"
                okText="删除用例" cancelText="取消" okButtonProps={{ danger: true }}
                onConfirm={async () => {
                  try {
                    await request(`/environments/${encodeURIComponent(environmentId)}/test-cases/${encodeURIComponent(activeCase.id)}`, {
                      method: 'DELETE',
                      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
                      body: JSON.stringify({ expected_revision: activeCase.revision }),
                    })
                    setActiveCaseId(undefined)
                    setHistoryNonce(n => n + 1)
                    onReload(environmentId)
                    void message.success('用例已删除，历史修订已保留')
                  } catch (cause) {
                    void message.error((cause as Error).message)
                  }
                }}>
                <Button size="small" danger>删除</Button>
              </Popconfirm>
            </Space>}
          </div>

          <div className="tb-ide-inspector-body">
            {!activeCase ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择左侧用例查看不可变修订、断言定义与绑定脚本" /> : (
              <Spin spinning={contextLoading}>
                {activeCase.deleted && <Alert type="info" showIcon style={{ marginBottom: 12 }}
                  message={`该用例已在修订 r${activeCase.revision} 标记删除`}
                  description="可在「修订历史与恢复」标签页中选择任意历史有效修订一键恢复。" />}

                <Tabs size="small" activeKey={detailTab} onChange={setDetailTab} items={[
                  {
                    key: 'spec',
                    label: `规格与断言 (${assertions?.length ?? 0})`,
                    children: activeCase.deleted ? (
                      <Typography.Text type="secondary">当前修订已删除，请切换至「修订历史与恢复」查看历史版本或恢复。</Typography.Text>
                    ) : <>
                      <div className="tb-meta-grid">
                        <div className="tb-meta-cell">
                          <span className="tb-meta-label">业务模块</span>
                          <span className="tb-meta-val">{activeCase.module ?? '—'}</span>
                        </div>
                        <div className="tb-meta-cell">
                          <span className="tb-meta-label">执行角色</span>
                          <span className="tb-meta-val">{activeCase.role ?? '—'}</span>
                        </div>
                        <div className="tb-meta-cell">
                          <span className="tb-meta-label">角色凭据</span>
                          <span className="tb-meta-val">
                            {context ? (context.role.registered
                              ? <StatusPill tone="passed">已登记 · #{context.role.company_id}</StatusPill>
                              : <StatusPill tone="warn">未登记</StatusPill>) : '—'}
                          </span>
                        </div>
                        <div className="tb-meta-cell">
                          <span className="tb-meta-label">写槽互斥</span>
                          <span className="tb-meta-val">
                            {context ? (context.environment.write_database_registered
                              ? <StatusPill tone="accent">已启用</StatusPill>
                              : <StatusPill tone="neutral">只读</StatusPill>) : '—'}
                          </span>
                        </div>
                      </div>

                      {activeCase.preconditions && <div className="tb-spec-block">
                        <div className="tb-spec-label">前置条件</div>
                        <div className="tb-spec-content">{activeCase.preconditions}</div>
                      </div>}

                      <div className="tb-spec-block">
                        <div className="tb-spec-label">规范化测试步骤</div>
                        <div className="tb-step-list">
                          {parseStepLines(activeCase.steps ?? '').map((step, index) => (
                            <div key={index} className="tb-step-item">
                              <span className="tb-step-num">{String(index + 1).padStart(2, '0')}</span>
                              <span>{step}</span>
                            </div>
                          ))}
                        </div>
                      </div>

                      <div className="tb-spec-block">
                        <div className="tb-spec-label">业务预期结果</div>
                        <div className="tb-spec-content">{activeCase.expected || '待补充'}</div>
                      </div>

                      <div className="tb-spec-label" style={{ marginTop: 14 }}>冻结断言规格 ({assertions?.length ?? 0})</div>
                      {assertions?.length ? <div className="tb-assertion-list">
                        {assertions.map(item => (
                          <div key={item.id} className="tb-assertion-item">
                            <Typography.Text code style={{ whiteSpace: 'nowrap' }}>{item.id}</Typography.Text>
                            <pre className="tb-code-box" style={{ maxWidth: '68%' }}>{displayTestValue(item.expected)}</pre>
                          </div>
                        ))}
                      </div> : <Alert type="warning" showIcon message="当前修订尚未登记结构化断言，不可绑定执行脚本" />}
                    </>,
                  },
                  {
                    key: 'impact',
                    label: <Space size={4}>
                      <span>引用影响面 ({refCount})</span>
                      {staleRefCount > 0 && <Badge count={staleRefCount} size="small" color="#d97706" />}
                    </Space>,
                    children: <>
                      {staleRefCount > 0 && <Alert type="warning" showIcon style={{ marginBottom: 10 }}
                        message={`有 ${staleRefCount} 项脚本修订仍绑定此用例的旧修订，建议同步脚本与工作流`} />}

                      {referencesLoading ? <Typography.Text type="secondary">正在加载脚本与工作流引用…</Typography.Text>
                        : references && (references.scripts.length > 0 || references.workflows.length > 0) ? <div className="tb-spec-block">
                        <div className="tb-spec-label">被哪些脚本和工作流使用（脚本 {references.scripts.length} · 工作流 {references.workflows.length}）</div>
                        <Space wrap size={[6, 6]}>
                          {references.scripts.map(item => (
                            <StatusPill key={`${item.script_id}@${item.script_revision}`} tone={item.stale ? 'warn' : 'running'} dot={item.stale}>
                              {item.path ?? `脚本编号 ${item.script_id}`} · 脚本版本 {item.script_revision} · 用例版本 r{item.case_revision}{item.stale ? '（用例版本已过期）' : ''}{item.active === false ? '（已归档）' : ''}
                            </StatusPill>
                          ))}
                          {references.workflows.map(wf => (
                            <StatusPill key={wf.workflow_id} tone="accent" dot={false}>工作流 · {wf.workflow_name}{wf.active === false ? '（已归档）' : ''}</StatusPill>
                          ))}
                        </Space>
                      </div> : references ? <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 12 }}>
                        当前用例暂无下游测试仓库脚本或工作流引用。
                      </Typography.Text> : <Alert type="error" showIcon message="脚本与工作流引用加载失败，请重新选择用例或刷新页面。" />}

                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: 14, marginBottom: 6 }}>
                        <div className="tb-spec-label" style={{ marginBottom: 0 }}>绑定当前用例版本的脚本 ({context?.scripts.length ?? 0})</div>
                        <Space size={8}>
                          {onManageScripts && <Button size="small" type="link" style={{ padding: 0 }}
                            onClick={() => onManageScripts(caseScriptIds)}>管理脚本</Button>}
                          {onCreateScriptForCase && !activeCase.deleted && activeCase.status === 'ready' && (
                            <Button size="small" type="link" icon={<PlusOutlined />} style={{ padding: 0 }}
                              onClick={() => onCreateScriptForCase(activeCase.id, caseScriptIds)}>
                              为此用例编写脚本
                            </Button>
                          )}
                        </Space>
                      </div>
                      {context?.scripts.length ? <Space direction="vertical" style={{ width: '100%' }} size={8}>
                        {context.scripts.map(script => <Card key={`${script.script_id}@${script.revision}`} size="small">
                          <Space wrap style={{ width: '100%', justifyContent: 'space-between' }}>
                            <div>
                              <Space size={6}>
                                <div>
                                  {script.path && script.repository_id && onOpenScript
                                    ? <Button type="link" size="small" style={{ padding: 0, height: 'auto' }}
                                      onClick={() => onOpenScript({
                                        repository_id: script.repository_id!, path: script.path!,
                                        revision: Number(script.revision.slice(1)), case_id: activeCase.id,
                                        script_ids: caseScriptIds,
                                      })}>{script.path}</Button>
                                    : script.path && <Typography.Text strong code>{script.path}</Typography.Text>}
                                  <div><Typography.Text type="secondary">脚本编号 {script.script_id}</Typography.Text></div>
                                </div>
                                <CodeChip>{script.revision}</CodeChip>
                                {!script.active && <StatusPill tone="neutral">已归档</StatusPill>}
                              </Space>
                              <div><Typography.Text type="secondary" code>SHA-256 {script.sha256.slice(0, 16)}…</Typography.Text></div>
                            </div>
                            {environmentId && script.active && <Button size="small" type="primary" ghost icon={<PlayCircleOutlined />}
                              onClick={() => onStageScript({
                                environment_id: environmentId, script_id: script.script_id, revision: script.revision,
                              })}>加入批次队列</Button>}
                          </Space>
                        </Card>)}
                      </Space> : <Typography.Text type="secondary" style={{ fontSize: 12.5 }}>
                        暂无绑定 r{activeCase.revision} 的自动化脚本，可点击右上角「为此用例编写脚本」或由 MCP 直接保存至当前环境默认仓库。
                      </Typography.Text>}
                    </>,
                  },
                  {
                    key: 'history',
                    label: `修订历史与恢复 (${history?.revisions.length ?? 0})`,
                    children: <Table rowKey="revision" size="small" loading={historyLoading} pagination={false}
                      dataSource={history?.revisions ?? []}
                      expandable={{
                        rowExpandable: rev => !rev.deleted,
                        expandedRowRender: rev => <Descriptions size="small" column={1} styles={{ label: { whiteSpace: 'nowrap' } }} items={[
                          { key: 'meta', label: '模块 / 角色', children: `${rev.module ?? '—'} · ${rev.role ?? '—'}` },
                          { key: 'pre', label: '前置条件', children: rev.preconditions || '无' },
                          { key: 'steps', label: '步骤', children: <span style={{ whiteSpace: 'pre-wrap' }}>{rev.steps}</span> },
                          { key: 'exp', label: '预期', children: rev.expected || '待补充' },
                          {
                            key: 'assertions', label: '断言', children: rev.assertions?.length
                              ? <pre className="tb-code-box">{JSON.stringify(rev.assertions, null, 2)}</pre>
                              : '未登记断言',
                          },
                        ]} />,
                      }}
                      columns={[
                        { title: '修订', dataIndex: 'revision', width: 64, render: rev => <CodeChip>r{rev}</CodeChip> },
                        {
                          title: '状态', dataIndex: 'status', width: 92, render: status =>
                            status === 'ready'
                              ? <StatusPill tone="passed">已就绪</StatusPill>
                              : status === 'deleted'
                                ? <StatusPill tone="neutral">已删除</StatusPill>
                                : <StatusPill tone="warn">待补充</StatusPill>,
                        },
                        { title: '提交人', dataIndex: 'username', width: 88, render: user => user || '—' },
                        {
                          title: '操作', key: 'action', width: 88, render: (_, rev) =>
                            !rev.deleted && (rev.revision !== activeCase.revision || activeCase.deleted) && environmentId ? (
                              <Popconfirm
                                title={`恢复到修订 r${rev.revision}？`}
                                description={`将基于 r${rev.revision} 生成新修订 r${activeCase.revision + 1}。`}
                                okText="确认恢复" cancelText="取消"
                                onConfirm={async () => {
                                  setRestoringRev(rev.revision)
                                  try {
                                    const restored = await request<TestCase>(
                                      `/environments/${encodeURIComponent(environmentId)}/test-cases/${encodeURIComponent(activeCase.id)}/restore`,
                                      {
                                        method: 'POST',
                                        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
                                        body: JSON.stringify({
                                          source_revision: rev.revision,
                                          expected_revision: activeCase.revision,
                                        }),
                                      },
                                    )
                                    setActiveCaseId(restored.id)
                                    setHistoryNonce(n => n + 1)
                                    onReload(environmentId)
                                    void message.success(`已恢复为新修订 r${restored.revision}`)
                                  } catch (cause) {
                                    void message.error((cause as Error).message)
                                  } finally {
                                    setRestoringRev(undefined)
                                  }
                                }}
                              >
                                <Button size="small" type="link" loading={restoringRev === rev.revision} style={{ padding: 0 }}>
                                  恢复此修订
                                </Button>
                              </Popconfirm>
                            ) : <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                              {rev.revision === activeCase.revision ? '当前' : '—'}
                            </Typography.Text>,
                        },
                      ]} />,
                  },
                ]} />
              </Spin>
            )}
          </div>
        </div>
      </div>
    </div>
    <Modal
      className="environment-form-modal"
      title={(
        <div className="env-modal-head">
          <span className="tb-brand-mark"><FileTextOutlined /></span>
          <div className="env-modal-head-copy">
            <span className="env-modal-head-title">
              <span>{caseEditor?.revision ? '编辑用例新修订' : '新建规范化 E2E 用例'}</span>
              {caseEditor?.revision ? <CodeChip>{caseEditor.id}</CodeChip> : null}
            </span>
            <span className="env-modal-head-sub">
              {caseEditor?.revision ? '保存后将生成新修订版本，保留历史修订可随时恢复' : '登记结构化业务步骤与预期断言，便于生成自动化脚本'}
            </span>
          </div>
        </div>
      )}
      open={Boolean(caseEditor)}
      destroyOnHidden
      footer={null}
      width={680}
      onCancel={() => { if (!savingCase) { setCaseEditor(undefined); setSaveCaseError(undefined) } }}
    >
      {caseEditor && <Form<{
        id: string; module: string; role: string; preconditions?: string; steps: string; expected?: string; assertionsJson?: string
      }>
        layout="vertical"
        form={caseForm}
        clearOnDestroy
        initialValues={{
          id: caseEditor.id,
          module: caseEditor.module,
          role: caseEditor.role,
          preconditions: caseEditor.preconditions,
          steps: caseEditor.steps,
          expected: caseEditor.expected,
          assertionsJson: (() => {
            const list = caseEditor.assertions ?? (context?.case.id === caseEditor.id && context.case.revision === caseEditor.revision
              ? context.case.assertions : undefined)
            return list ? JSON.stringify(list, null, 2) : undefined
          })(),
        }}
        onFinish={values => {
          if (!environmentId) return
          setSavingCase(true)
          setSaveCaseError(undefined)
          let parsedAssertions: unknown = undefined
          if (values.assertionsJson && values.assertionsJson.trim()) {
            try {
              parsedAssertions = JSON.parse(values.assertionsJson)
              if (!Array.isArray(parsedAssertions)) throw new Error()
            } catch {
              setSavingCase(false)
              setSaveCaseError('自定义断言须为合法 JSON 数组（留空将自动使用标准 E2E 通过断言）')
              return
            }
          }
          const payload = {
            cases: [{
              id: caseEditor.revision === 0 ? values.id?.trim() || caseEditor.id : caseEditor.id,
              expected_revision: caseEditor.revision,
              module: values.module.trim(),
              role: values.role.trim(),
              preconditions: values.preconditions?.trim() ?? '',
              steps: values.steps.trim(),
              expected: values.expected?.trim() ?? '',
              ...(parsedAssertions !== undefined ? { assertions: parsedAssertions } : {}),
            }],
          }
          request<TestCase[]>(`/environments/${encodeURIComponent(environmentId)}/test-cases`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
            body: JSON.stringify(payload),
          }).then(saved => {
            setCaseEditor(undefined)
            if (saved[0]?.id) setActiveCaseId(saved[0].id)
            setHistoryNonce(n => n + 1)
            onReload(environmentId)
          }).catch((cause: Error) => {
            setSaveCaseError(cause.message)
          }).finally(() => {
            setSavingCase(false)
          })
        }}
      >
        <div className="tb-form-grid">
          <Form.Item name="module" label="Odoo 业务模块" rules={[{ required: true, whitespace: true }]}>
            <AutoComplete
              options={Array.from(new Set([...knownModules, ...COMMON_ODOO_MODULES])).map(value => ({ value }))}
              filterOption
              onChange={val => {
                if (caseEditor.revision === 0 && !caseForm.isFieldTouched('id')) {
                  caseForm.setFieldValue('id', computeNextCaseId(val, rows))
                }
              }}
            >
              <Input maxLength={120} placeholder="点选下方常用模块或直接输入" />
            </AutoComplete>
          </Form.Item>
          <Form.Item name="role" label="执行角色（默认继承环境账号）" rules={[{ required: true, whitespace: true }]}>
            <AutoComplete options={knownRoles.length ? knownRoles : [{ value: 'default', label: 'default · 环境默认账号' }]} filterOption>
              <Input maxLength={120} placeholder="默认 default" />
            </AutoComplete>
          </Form.Item>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, marginTop: -8, marginBottom: 12 }}>
          <div className="tb-quick-chips">
            <Typography.Text type="secondary" style={{ fontSize: 11.5, lineHeight: '22px' }}>模块快选：</Typography.Text>
            {Array.from(new Set([...knownModules, ...COMMON_ODOO_MODULES])).slice(0, 8).map(mod => (
              <button key={mod} type="button" className="tb-quick-chip" onClick={() => {
                caseForm.setFieldValue('module', mod)
                if (caseEditor.revision === 0 && !caseForm.isFieldTouched('id')) {
                  caseForm.setFieldValue('id', computeNextCaseId(mod, rows))
                }
              }}>{mod}</button>
            ))}
          </div>
          <div className="tb-quick-chips">
            <Typography.Text type="secondary" style={{ fontSize: 11.5, lineHeight: '22px' }}>角色快选：</Typography.Text>
            {Array.from(new Set(['default', ...registeredRoles])).slice(0, 5).map(role => (
              <button key={role} type="button" className="tb-quick-chip" onClick={() => caseForm.setFieldValue('role', role)}>
                {role === 'default' ? 'default (默认)' : role}
              </button>
            ))}
          </div>
        </div>
        {caseEditor.revision === 0 && <div style={{ marginBottom: 12 }}>
          <div className="tb-quick-chips">
            <Typography.Text type="secondary" style={{ fontSize: 11.5, lineHeight: '22px' }}>一键填充模板：</Typography.Text>
            {STEP_TEMPLATES.map(tpl => (
              <button key={tpl.label} type="button" className="tb-quick-chip" onClick={() => {
                caseForm.setFieldsValue({
                  preconditions: tpl.preconditions,
                  steps: tpl.steps,
                  expected: tpl.expected,
                })
              }}>{tpl.label}</button>
            ))}
          </div>
        </div>}
        <Form.Item name="preconditions" label="前置条件（可选）">
          <Input.TextArea autoSize={{ minRows: 2, maxRows: 4 }} placeholder="可点击上方模板一键填入，或留空" />
        </Form.Item>
        <Form.Item name="steps" label="规范化操作步骤" rules={[{ required: true, whitespace: true }]}>
          <Input.TextArea autoSize={{ minRows: 3, maxRows: 8 }} placeholder="1. 创建或打开业务单据...\n2. 页面触发确认/审批动作..." />
        </Form.Item>
        <Form.Item name="expected" label="预期结果说明">
          <Input.TextArea autoSize={{ minRows: 2, maxRows: 4 }} placeholder="业务状态与页面/数据预期结果" />
        </Form.Item>
        <details className="tb-form-details" open={caseEditor.revision > 0 || undefined}>
          <summary>自动生成编号与高级断言（默认自动生成，无需手填）</summary>
          <Form.Item name="id" label="用例 ID（已按模块自动递增）">
            <Input disabled={caseEditor.revision > 0} maxLength={80} placeholder={caseEditor.id} />
          </Form.Item>
          <Form.Item name="assertionsJson" label="断言定义 JSON（可选）"
            extra="留空使用标准 E2E 通过断言，由 pytest 的 JUnit 结果判定。">
            <Input.TextArea autoSize={{ minRows: 2, maxRows: 5 }} spellCheck={false}
              placeholder='[{"id":"e2e_passed","expected":true}]' />
          </Form.Item>
        </details>
        {saveCaseError && <Alert type="error" showIcon message={saveCaseError} style={{ marginBottom: 12 }} />}
        <Button type="primary" htmlType="submit" loading={savingCase}>保存用例修订</Button>
      </Form>}
    </Modal>
  </>
}
