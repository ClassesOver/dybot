import { useEffect, useRef, useState } from 'react'
import { PageContainer } from '@ant-design/pro-layout'
import { Alert, App, Button, Card, Checkbox, Descriptions, Dropdown, Empty, Form, Input, InputNumber, Modal, Segmented, Select, Space, Spin, Table, Tabs, Tag, Typography } from 'antd'
import { ArrowRightOutlined, BranchesOutlined, CheckCircleOutlined, LinkOutlined, MoreOutlined, PlayCircleOutlined, SettingOutlined, UserOutlined } from '@ant-design/icons'
import { comparisonSymbols, conditionRules, edgeLabel, isEndNode, newBranch, nodeKinds, reconnectEdge, swapConditionPriority, type ApprovalEdge, type ApprovalGraph, type ApprovalNode, type ApprovalRule, type ApprovalRuleGroup, type GraphIssue } from './approval-graph'
import { RequestError, request, type Environment, type Session } from './client'
import { useUnsavedChangesGuard } from './navigation'
import './approvals.css'

type Workflow = { id: string; name: string; model_name: string; environment_id: string; current_revision: number }
type Draft = Workflow & {
  revision: number; canvas_path?: string; graph: ApprovalGraph; issues?: GraphIssue[]
}
type NativeRule = NonNullable<ApprovalGraph['edges'][number]['rule']>
type NativeProperties = { base: Draft } & (
  { kind: 'node'; node: ApprovalNode } | { kind: 'edge'; edge: ApprovalEdge }
)
const emptyCanvasRule: NativeRule = { field: '', operator: 'ge', value_type: 'number', value: '' }
const emptyCanvasRuleGroup: ApprovalRuleGroup = { kind: 'group', logic: 'and', conditions: [emptyCanvasRule] }
type CanvasStructure = { base: Draft; mode: 'node' | 'connect' | 'insert'; edge?: ApprovalEdge;
  source?: string; target?: string; nodeKind?: ApprovalNode['kind']; position?: CanvasPoint; id: string }
const canvasNodeTools = [
  { kind: 'start', Icon: PlayCircleOutlined },
  { kind: 'end', Icon: CheckCircleOutlined },
  { kind: 'approval', Icon: UserOutlined },
  { kind: 'transition', Icon: ArrowRightOutlined },
  { kind: 'condition', Icon: BranchesOutlined },
] as const
type PaletteKind = typeof canvasNodeTools[number]['kind']
type CanvasPoint = { x: number; y: number }
const nodeDragType = 'application/x-wkfbot-node'

function RuleExpressionEditor({
  expression, path, fields, fieldTypes, onChange, onRemove,
}: {
  expression: ApprovalRule | ApprovalRuleGroup
  path: string
  fields?: Record<string, string>
  fieldTypes?: Record<string, NativeRule['value_type']>
  onChange: (expression: ApprovalRule | ApprovalRuleGroup) => void
  onRemove?: () => void
}) {
  if ('field' in expression) {
    const rule = expression
    const id = `native-rule-${path}`
    return <Card size="small" title="字段条件" extra={onRemove && <Button type="link" danger onClick={onRemove}>移除</Button>}>
      <Form.Item label="条件字段" htmlFor={`${id}-field`}>
        {fields && Object.keys(fields).length ? <Select id={`${id}-field`} showSearch allowClear optionFilterProp="label"
          value={rule.field || undefined}
          options={[
            ...(rule.field && !Object.hasOwn(fields, rule.field)
              ? [{ value: rule.field, label: `${rule.field_label || rule.field} (${rule.field}，未映射)` }]
              : []),
            ...Object.entries(fields).map(([field, label]) => ({ value: field, label: `${label} (${field})` })),
          ]}
          onChange={field => {
            const value_type = field ? fieldTypes?.[field] ?? rule.value_type : rule.value_type
            const typeChanged = Boolean(field && value_type !== rule.value_type)
            onChange({ ...rule, field: field || '', field_label: field ? fields[field] || null : null, value_type,
              value: !typeChanged ? rule.value : value_type === 'boolean' ? false
                : value_type === 'date' || value_type === 'datetime' || typeof rule.value === 'boolean' ? '' : rule.value,
              operator: ['boolean', 'many2one'].includes(value_type) && rule.operator !== 'eq' && rule.operator !== 'ne' ? 'eq' : rule.operator })
          }} />
          : <Input id={`${id}-field`} value={rule.field}
            onChange={event => onChange({ ...rule, field: event.target.value })} />}
      </Form.Item>
      <Form.Item label="字段类型" htmlFor={`${id}-type`}>
        <Select id={`${id}-type`} value={rule.value_type}
          options={[{ value: 'number', label: '数值' }, { value: 'text', label: '文本' },
            { value: 'boolean', label: '布尔值' }, { value: 'date', label: '日期' }, { value: 'datetime', label: '日期时间' },
            { value: 'many2one', label: '关联记录' }]}
          onChange={value_type => onChange({ ...rule, value_type,
            value: value_type === 'boolean' ? false : value_type === 'date' || value_type === 'datetime' ? '' : String(rule.value),
            operator: ['boolean', 'many2one'].includes(value_type) && rule.operator !== 'eq' && rule.operator !== 'ne' ? 'eq' : rule.operator })} />
      </Form.Item>
      <Form.Item label="运算符" htmlFor={`${id}-operator`}>
        <Select id={`${id}-operator`} value={rule.operator}
          options={(Object.keys(comparisonSymbols) as NativeRule['operator'][])
            .filter(value => !['boolean', 'many2one'].includes(rule.value_type) || value === 'eq' || value === 'ne')
            .map(value => ({ value, label: comparisonSymbols[value] }))}
          onChange={operator => onChange({ ...rule, operator })} />
      </Form.Item>
      <Form.Item label="比较值" htmlFor={`${id}-value`}>
        {rule.value_type === 'many2one'
          ? <Space direction="vertical">
            <Checkbox checked={rule.value === false} onChange={event => onChange({
              ...rule, value: event.target.checked ? false : '',
            })}>关联记录为空</Checkbox>
            {rule.value !== false && <Input id={`${id}-value`} type="number" min={1} step={1}
              inputMode="numeric" value={String(rule.value)}
              onChange={event => onChange({ ...rule, value: event.target.value })} />}
          </Space>
          : rule.value_type === 'boolean'
          ? <Select id={`${id}-value`} value={String(rule.value)}
            options={[{ value: 'true', label: '是' }, { value: 'false', label: '否' }]}
            onChange={value => onChange({ ...rule, value: value === 'true' })} />
          : <Input id={`${id}-value`} type={rule.value_type === 'date' ? 'date'
            : rule.value_type === 'datetime' ? 'datetime-local' : undefined}
            step={rule.value_type === 'datetime' ? 1 : undefined}
            value={rule.value_type === 'datetime' ? String(rule.value).replace(' ', 'T').slice(0, 19) : String(rule.value)}
            inputMode={rule.value_type === 'number' ? 'decimal' : undefined}
            onChange={event => onChange({ ...rule, value: event.target.value })} />}
      </Form.Item>
      <Form.Item label="单位" htmlFor={`${id}-unit`}>
        <Input id={`${id}-unit`} maxLength={20} value={rule.unit ?? ''}
          onChange={event => onChange({ ...rule, unit: event.target.value || null })} />
      </Form.Item>
    </Card>
  }

  const group = expression
  const updateCondition = (index: number, next: ApprovalRule | ApprovalRuleGroup) => onChange({
    ...group, conditions: group.conditions.map((condition, conditionIndex) => conditionIndex === index ? next : condition),
  })
  return <Card size="small" title="条件组" extra={<Space>
    <Select aria-label="组内逻辑" value={group.logic} style={{ width: 170 }}
      options={[{ value: 'and', label: '全部满足（AND）' }, { value: 'or', label: '任一满足（OR）' }]}
      onChange={logic => onChange({ ...group, logic })} />
    {onRemove && <Button type="link" danger onClick={onRemove}>移除组</Button>}
  </Space>}>
    {group.conditions.map((condition, index) => <div key={index}>
      {index > 0 && <Typography.Text type="secondary">{group.logic === 'and' ? '且' : '或'}</Typography.Text>}
      <RuleExpressionEditor expression={condition} path={`${path}-${index}`} fields={fields} fieldTypes={fieldTypes}
        onChange={next => updateCondition(index, next)}
        onRemove={group.conditions.length > 1 ? () => onChange({
          ...group, conditions: group.conditions.filter((_, conditionIndex) => conditionIndex !== index),
        }) : undefined} />
    </div>)}
    <Space>
      <Button onClick={() => onChange({ ...group, conditions: [...group.conditions, emptyCanvasRule] })}>添加字段条件</Button>
      <Button onClick={() => onChange({ ...group, conditions: [...group.conditions, emptyCanvasRuleGroup] })}>添加嵌套组</Button>
    </Space>
  </Card>
}

function hasBoundaryNode(graph: ApprovalGraph, kind: ApprovalNode['kind']) {
  return graph.nodes.some(node => kind === 'start' ? node.kind === 'start' : kind === 'end' && isEndNode(node.kind))
}
function canAcceptOutgoingEdge(graph: ApprovalGraph, node: ApprovalNode, excludingEdgeId?: string) {
  const outgoing = graph.edges.filter(edge => edge.source === node.id && edge.id !== excludingEdgeId)
  if (node.kind === 'start' || node.kind === 'transition') return outgoing.length === 0
  if (node.kind === 'approval') return outgoing.length < 2 &&
    outgoing.every(edge => edge.decision === 'approve' || edge.decision === 'reject') &&
    new Set(outgoing.map(edge => edge.decision)).size < 2
  return node.kind === 'condition'
}
type DraftHistory = { revision: number; username: string }
type PublicationStatus = { environment_id: string; active_revision: number; revision: number }
type DraftIdentity = Pick<Workflow, 'name' | 'model_name'>
type TrialOutcome = {
  status: 'approved' | 'rejected' | 'missing_fields' | 'invalid_fields' | 'empty_approval_group' | 'pending_decision'
  node_id: string
  edge_ids: string[]
  candidates: string[]
  missing_fields: string[]
  invalid_fields: string[]
  branches?: {
    node_id: string
    edge_id: string | null
    checks: { edge_id: string; field: string; operator: NativeRule['operator']; expected: string | boolean
      actual: string | boolean | null; matched: boolean | null }[]
  }[]
}
type TrialInputs = {
  record_id?: number | null
  values?: Record<string, unknown>
  groups?: Record<string, string[]>
  decisions?: Record<string, 'approve' | 'reject'>
}
type TrialResult = { revision: number } & ({ outcome: TrialOutcome } | { error: string })

const trialStatuses = {
  approved: { label: '已通过', color: 'success' },
  rejected: { label: '已驳回', color: 'error' },
  missing_fields: { label: '缺少字段', color: 'warning' },
  invalid_fields: { label: '字段值无效', color: 'warning' },
  empty_approval_group: { label: '审批组为空', color: 'warning' },
  pending_decision: { label: '等待审批决定', color: 'processing' },
}

function trialBranchDetails(graph: ApprovalGraph, outcome: TrialOutcome) {
  const edges = new Map(graph.edges.map(edge => [edge.id, edge]))
  const nodes = new Map(graph.nodes.map(node => [node.id, node]))
  const valueLabel = (value: string | boolean) => typeof value === 'boolean' ? (value ? '是' : '否') : value
  return outcome.branches?.map(branch => {
    const chosen = branch.edge_id ? edges.get(branch.edge_id) : undefined
    const node = nodes.get(branch.node_id)
    const exit = chosen && nodes.get(chosen.target)
    return <div key={branch.node_id} className="approval-branch">
      <Typography.Text strong>{node?.label || branch.node_id}</Typography.Text>
      <Typography.Text>{chosen ? `选择「${edgeLabel(chosen)}」 → ${exit?.label || chosen.target}` : '未选择出口'}</Typography.Text>
      <ul>{branch.checks.map(check => {
        const rule = edges.get(check.edge_id)?.rule
        const field = rule?.field_label || check.field
        const expression = `${valueLabel(check.actual ?? '')} ${comparisonSymbols[check.operator]} ${valueLabel(check.expected)}`
        return <li key={check.edge_id}>
          <Typography.Text>{field} · {check.matched === null ? '值类型不匹配' : expression}{rule?.unit && check.matched !== null ? ` ${rule.unit}` : ''}</Typography.Text>
          <Tag color={check.matched === null ? 'warning' : check.matched ? 'success' : 'default'}>
            {check.matched === null ? '无效' : check.matched ? '命中' : '未命中'}
          </Tag>
        </li>
      })}</ul>
    </div>
  })
}

function trialPathDifference(current: Draft, comparison: Draft | undefined, result: TrialResult[]) {
  const [first, second] = result
  if (!comparison || !first || !second || !('outcome' in first) || !('outcome' in second)) return
  const routes = [first, second].map(({ revision, outcome }) => {
    const graph = revision === comparison.revision ? comparison.graph : current.graph
    const edges = new Map(graph.edges.map(edge => [edge.id, edge]))
    return { revision, outcome, graph, edges: outcome.edge_ids.map(id => edges.get(id)) }
  })
  const [old, next] = routes
  for (let i = 0; i < Math.max(old.edges.length, next.edges.length); i++) {
    const a = old.edges[i]
    const b = next.edges[i]
    if (a?.id === b?.id && a?.source === b?.source && a?.target === b?.target) continue
    return routes.map(({ revision, outcome, graph, edges }) => {
      const edge = edges[i]
      const label = (id: string) => graph.nodes.find(node => node.id === id)?.label || id
      return `r${revision} ${edge ? `${label(edge.source)} → ${label(edge.target)}（${edgeLabel(edge)}）`
        : `停在 ${label(outcome.node_id)}（${trialStatuses[outcome.status].label}）`}`
    }).join('；')
  }
}

const initialApprovalGraph: ApprovalGraph = {
  schema_version: 1,
  nodes: [],
  edges: [],
}

function canvasToken(value: string) {
  const bytes = new TextEncoder().encode(value)
  const encoded = btoa(Array.from(bytes, byte => String.fromCharCode(byte)).join(''))
  return encoded.replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '')
}

function canvasCellId(kind: 'node' | 'edge', id: string) {
  return kind + '-' + canvasToken(id)
}

function readCanvasSelection(frame: Window, point?: CanvasPoint): Promise<{ revision: number; cells: string[]; point?: CanvasPoint }> {
  return new Promise((resolve, reject) => {
    const requestId = crypto.randomUUID()
    const cleanup = () => {
      window.clearTimeout(timeout)
      window.removeEventListener('message', onMessage)
    }
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== location.origin || event.source !== frame
        || event.data?.type !== 'dybot-canvas-selection' || event.data.requestId !== requestId) return
      cleanup()
      if (!Array.isArray(event.data.cells)) {
        reject(new Error('画布正在加载或保存，请稍后重试。'))
        return
      }
      resolve(event.data)
    }
    const timeout = window.setTimeout(() => {
      cleanup()
      reject(new Error('画布未响应，请确认已加载最新画布资源。'))
    }, 3000)
    window.addEventListener('message', onMessage)
    frame.postMessage({ type: 'dybot-read-selection', requestId, point }, location.origin)
  })
}

function watchDrawio(shell: HTMLIFrameElement, open: () => void, place: (kind: PaletteKind, point: CanvasPoint) => void) {
  let stopWatchingFrame: (() => void) | undefined
  let observer: MutationObserver | undefined
  function watchShell() {
    observer?.disconnect()
    stopWatchingFrame?.()
    const document = shell.contentDocument
    if (!document?.body) return
    let inner: HTMLIFrameElement | null = null
    function attach() {
      const frame = document?.querySelector<HTMLIFrameElement>('iframe[src*="/drawio/"]')
      if (!frame || frame === inner) return
      stopWatchingFrame?.()
      inner = frame
      let stopWatchingDocument: (() => void) | undefined
      function watchEditor() {
        stopWatchingDocument?.()
        const editor = frame?.contentDocument
        if (!editor) return
        let start: { x: number; y: number } | undefined
        let timer: number | undefined
        const down = (event: PointerEvent) => {
          window.clearTimeout(timer)
          start = event.isPrimary && event.button === 0 ? { x: event.clientX, y: event.clientY } : undefined
        }
        const up = (event: PointerEvent) => {
          if (start && event.isPrimary && Math.hypot(event.clientX - start.x, event.clientY - start.y) <= 5) {
            timer = window.setTimeout(open, 200)
          }
          start = undefined
        }
        const acceptsNode = (event: DragEvent) => event.dataTransfer?.types.includes(nodeDragType) &&
          (event.target as Element | null)?.closest('.geDiagramContainer')
        const dragOver = (event: DragEvent) => {
          if (!acceptsNode(event) || !event.dataTransfer) return
          event.preventDefault()
          event.stopPropagation()
          event.dataTransfer.dropEffect = 'copy'
        }
        const drop = (event: DragEvent) => {
          if (!acceptsNode(event)) return
          event.preventDefault()
          event.stopPropagation()
          const node = canvasNodeTools.find(tool => tool.kind === event.dataTransfer?.getData(nodeDragType))
          if (node) place(node.kind, { x: event.clientX, y: event.clientY })
        }
        editor.addEventListener('pointerdown', down, true)
        editor.addEventListener('pointerup', up, true)
        editor.addEventListener('dragover', dragOver, true)
        editor.addEventListener('drop', drop, true)
        stopWatchingDocument = () => {
          window.clearTimeout(timer)
          editor.removeEventListener('pointerdown', down, true)
          editor.removeEventListener('pointerup', up, true)
          editor.removeEventListener('dragover', dragOver, true)
          editor.removeEventListener('drop', drop, true)
        }
      }
      frame.addEventListener('load', watchEditor)
      watchEditor()
      stopWatchingFrame = () => {
        frame.removeEventListener('load', watchEditor)
        stopWatchingDocument?.()
      }
    }
    observer = new MutationObserver(attach)
    observer.observe(document.body, { childList: true, subtree: true })
    attach()
  }
  shell.addEventListener('load', watchShell)
  watchShell()
  return () => {
    shell.removeEventListener('load', watchShell)
    observer?.disconnect()
    stopWatchingFrame?.()
  }
}
type RevisionChange = {
  key: string; kind: 'nodes' | 'edges'; id: string; action: string
  before: Record<string, unknown> | null; after: Record<string, unknown> | null
}

function revisionChanges(before: Draft, after: Draft): RevisionChange[] {
  return (['nodes', 'edges'] as const).flatMap(kind => {
    const oldParts = new Map(before.graph[kind].map(part => [part.id, part]))
    const newParts = new Map(after.graph[kind].map(part => [part.id, part]))
    return Array.from(new Set([...oldParts.keys(), ...newParts.keys()])).flatMap<RevisionChange>(id => {
      const oldPart = oldParts.get(id)
      const newPart = newParts.get(id)
      if (!oldPart || !newPart) return [{
        key: JSON.stringify([kind, id]), kind, id,
        action: oldPart ? '删除' : '新增', before: oldPart ?? null, after: newPart ?? null,
      }]
      const oldValues = Object.fromEntries(Object.entries(oldPart))
      const newValues = Object.fromEntries(Object.entries(newPart))
      const fields = Object.keys({ ...oldValues, ...newValues }).filter(field =>
        JSON.stringify(oldValues[field]) !== JSON.stringify(newValues[field]))
      if (!fields.length) return []
      return [{
        key: JSON.stringify([kind, id]), kind, id, action: '修改',
        before: Object.fromEntries(fields.map(field => [field, oldValues[field]])),
        after: Object.fromEntries(fields.map(field => [field, newValues[field]])),
      }]
    })
  })
}

export function Approvals({ session, environments }: { session: Session; environments: Environment[] }) {
  const { message, modal } = App.useApp()
  const [createForm] = Form.useForm<DraftIdentity>()
  const [linkedId, setLinkedId] = useState(() => new URLSearchParams(window.location.search).get('workflow'))
  const [environment, setEnvironment] = useState<string>()
  const [rows, setRows] = useState<Workflow[]>()
  const [listError, setListError] = useState<string>()
  const [listVersion, setListVersion] = useState(0)
  const [draft, setDraft] = useState<Draft>()
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState<string>()
  const [activeTab, setActiveTab] = useState('canvas')
  const [canvasMode, setCanvasMode] = useState<'preview' | 'layout'>('preview')
  const [nativeProperties, setNativeProperties] = useState<NativeProperties>()
  const [nativePropertiesChanged, setNativePropertiesChanged] = useState(false)
  useUnsavedChangesGuard(nativePropertiesChanged, '审批画布属性有未保存修改。仍要离开此页面吗？')
  const [canvasStructure, setCanvasStructure] = useState<CanvasStructure>()
  const canvasFrame = useRef<HTMLIFrameElement>(null)
  const [mapping, setMapping] = useState<{
    fields: Record<string, string>; field_types: Record<string, NativeRule['value_type']>; roles: Record<string, number>
  }>()
  const [mappingLoading, setMappingLoading] = useState(false)
  const [mappingError, setMappingError] = useState<string>()
  const [mappingVersion, setMappingVersion] = useState(0)
  const [example, setExample] = useState('{}')
  const [trialMode, setTrialMode] = useState<'form' | 'json'>('form')
  const [trialInputs, setTrialInputs] = useState<TrialInputs>({})
  const [result, setResult] = useState<TrialResult[]>()
  const [history, setHistory] = useState<DraftHistory[]>()
  const [comparison, setComparison] = useState<Draft>()
  const [selectionId, setSelectionId] = useState<string>()
  const [pending, setPending] = useState<{ key: string; id: string }>()
  const [busy, setBusy] = useState(false)
  const [publication, setPublication] = useState<PublicationStatus & { request_id: string }>()
  const [publishError, setPublishError] = useState<string>()
  const [publishConflict, setPublishConflict] = useState(false)
  const [publishing, setPublishing] = useState(false)
  const [receipt, setReceipt] = useState<{ revision: number; snapshot_id: number }>()
  const editingLayout = canvasMode === 'layout'
  const trialGraphs = comparison && draft ? [draft.graph, comparison.graph] : draft ? [draft.graph] : []
  const trialFields = new Map<string, NonNullable<ApprovalGraph['edges'][number]['rule']>>()
  const trialRoles = new Set<string>()
  const trialNodes = new Map<string, ApprovalGraph['nodes'][number]>()
  for (const graph of trialGraphs) {
    for (const edge of graph.edges) {
      for (const rule of conditionRules(edge)) {
        if (rule?.field && !trialFields.has(rule.field)) trialFields.set(rule.field, rule)
      }
    }
    for (const node of graph.nodes) {
      if (node.kind !== 'approval') continue
      if (node.assignee_ref) trialRoles.add(node.assignee_ref)
      if (!trialNodes.has(node.id)) trialNodes.set(node.id, node)
    }
  }

  function updateTrialInput<K extends 'values' | 'groups' | 'decisions'>(
    kind: K, key: string, value: NonNullable<TrialInputs[K]>[string] | undefined,
  ) {
    const entries: Record<string, unknown> = { ...(trialInputs[kind] ?? {}) }
    if (value === undefined) delete entries[key]
    else Object.defineProperty(entries, key, { value, enumerable: true, configurable: true })
    setTrialInputs({ ...trialInputs, [kind]: entries })
    setResult(undefined)
  }

  function changeTrialMode() {
    if (trialMode === 'form') {
      setExample(JSON.stringify(trialInputs, null, 2))
      setTrialMode('json')
      return
    }
    try {
      const input = JSON.parse(example) as TrialInputs | null
      if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('试跑输入必须是 JSON 对象。')
      if (input.record_id != null) throw new Error('Odoo 单据试跑请使用 JSON 模式。')
      for (const entries of [input.values, input.groups, input.decisions]) {
        if (entries !== undefined && (!entries || typeof entries !== 'object' || Array.isArray(entries)))
          throw new Error('values、groups 和 decisions 必须是 JSON 对象。')
      }
      if (Object.values(input.groups ?? {}).some(group => !Array.isArray(group) || group.some(item => typeof item !== 'string')))
        throw new Error('审批组必须使用审批人名称数组。')
      if (Object.values(input.decisions ?? {}).some(value => value !== 'approve' && value !== 'reject'))
        throw new Error('审批决定必须为 approve 或 reject。')
      setTrialInputs(input)
      setTrialMode('form')
    } catch (error) {
      void message.error(error instanceof SyntaxError ? '请输入有效的 JSON。' : (error as Error).message)
    }
  }
  useEffect(() => {
    setMapping(undefined)
    setMappingError(undefined)
    if (!draft) {
      setMappingLoading(false)
      return
    }
    setMappingLoading(true)
    const controller = new AbortController()
    request<{ models: { fields: Record<string, string>; field_types: Record<string, NativeRule['value_type']>;
      roles: Record<string, number> }[] }>(
      '/environments/' + encodeURIComponent(draft.environment_id) + '/workflow-catalog?model_name=' + encodeURIComponent(draft.model_name),
      { signal: controller.signal },
    ).then(data => {
      if (controller.signal.aborted) return
      const model = data.models[0]
      setMapping(model ? { ...model, field_types: model.field_types ?? {} }
        : { fields: {}, field_types: {}, roles: {} })
      setMappingError(undefined)
    })
      .catch((error: Error) => { if (!controller.signal.aborted) setMappingError(error.message) })
      .finally(() => { if (!controller.signal.aborted) setMappingLoading(false) })
    return () => controller.abort()
  }, [draft?.environment_id, draft?.model_name, mappingVersion])
  const currentGraph = draft?.graph
  const publicationIssues: GraphIssue[] = []
  if (mapping && currentGraph) {
    for (const node of currentGraph.nodes) {
      if (node.kind === 'approval' && node.assignee_ref && !Object.hasOwn(mapping.roles, node.assignee_ref))
        publicationIssues.push({ node_id: node.id, message: '发布前需映射审批角色 ' + node.assignee_ref })
    }
    for (const edge of currentGraph.edges) {
      for (const rule of conditionRules(edge)) {
        if (rule?.field && !Object.hasOwn(mapping.fields, rule.field))
          publicationIssues.push({ node_id: edge.source, edge_id: edge.id, message: '发布前需映射字段 ' + rule.field })
        else if (rule?.field && mapping.field_types[rule.field] && rule.value_type !== mapping.field_types[rule.field])
          publicationIssues.push({ node_id: edge.source, edge_id: edge.id, message: '条件类型需与模型字段类型一致 ' + rule.field })
      }
    }
  }

  async function perform(action: () => Promise<void>) {
    setBusy(true)
    try { await action() }
    catch (error) {
      void message.error(error instanceof SyntaxError ? '请输入有效的 JSON。' : (error as Error).message)
    } finally { setBusy(false) }
  }

  function show(next: Draft) {
    setDraft(next)
    setRows(current => current?.map(row => row.id === next.id ? next : row))
    setReceipt(undefined)
    setCanvasMode('preview')
    setNativeProperties(undefined)
    setNativePropertiesChanged(false)
    setCanvasStructure(undefined)
    setResult(undefined)
    setHistory(undefined)
    setComparison(undefined)
    setSelectionId(undefined)
  }

  function setDraftLink(id?: string) {
    const url = new URL(window.location.href)
    if (id) url.searchParams.set('workflow', id)
    else url.searchParams.delete('workflow')
    window.history.replaceState(window.history.state, '', url)
  }

  async function copyDraftLink(id: string) {
    const url = new URL('/wkf', window.location.origin)
    url.searchParams.set('workflow', id)
    try {
      await navigator.clipboard.writeText(url.href)
      void message.success('已复制审批链接')
    } catch {
      modal.info({
        title: '审批链接',
        content: <Input aria-label="审批链接" value={url.href} readOnly onFocus={event => event.target.select()} />,
      })
    }
  }

  function openDraft(next: Draft) {
    show(next)
    setActiveTab('canvas')
    setExample('{}')
    setTrialInputs({})
    setTrialMode('form')
    setDraftLink(next.id)
  }

  useEffect(() => {
    if (!linkedId) return
    const controller = new AbortController()
    setBusy(true)
    request<Draft>('/workflows/' + encodeURIComponent(linkedId), { signal: controller.signal })
      .then(next => {
        if (controller.signal.aborted) return
        setEnvironment(next.environment_id)
        openDraft(next)
      })
      .catch((error: Error) => {
        if (controller.signal.aborted) return
        void message.error(error.message)
        setDraftLink()
        setLinkedId(null)
        setBusy(false)
      })
      .finally(() => { if (!controller.signal.aborted) setBusy(false) })
    return () => controller.abort()
  }, [linkedId, message])

  useEffect(() => {
    if (!linkedId && environments.length === 1) setEnvironment(current => current ?? environments[0].id)
  }, [environments, linkedId])

  useEffect(() => {
    if (!environment) return
    const controller = new AbortController()
    setRows(undefined)
    setListError(undefined)
    request<Workflow[]>('/environments/' + encodeURIComponent(environment) + '/workflows', { signal: controller.signal })
      .then(items => { if (!controller.signal.aborted) { setRows(items); setListError(undefined) } })
      .catch((error: Error) => { if (!controller.signal.aborted) setListError(error.message) })
    return () => controller.abort()
  }, [environment, listVersion])

  const path = draft && '/workflows/' + encodeURIComponent(draft.id)
  useEffect(() => {
    const shell = canvasFrame.current
    if (!editingLayout || !path || !shell || busy || nativePropertiesChanged || canvasStructure) return
    const controller = new AbortController()
    let selectionRequest = 0
    const detach = watchDrawio(shell, () => {
      const frame = shell.contentWindow
      if (!frame) return
      const attempt = ++selectionRequest
      void readCanvasSelection(frame).then(async ({ revision, cells }) => {
        if (controller.signal.aborted || attempt !== selectionRequest || cells.length !== 1 ||
          typeof cells[0] !== 'string' || !/^(node|edge)-/.test(cells[0])) return
        const base = await request<Draft>(path + '?revision=' + revision, { signal: controller.signal })
        if (controller.signal.aborted || attempt !== selectionRequest) return
        const node = base.graph.nodes.find(node => canvasCellId('node', node.id) === cells[0])
        const edge = base.graph.edges.find(edge => canvasCellId('edge', edge.id) === cells[0])
        if (node) setNativeProperties({ base, kind: 'node', node })
        if (edge) setNativeProperties({ base, kind: 'edge', edge })
      }).catch(() => {
        // The canvas may be loading or saving when the click arrives.
      })
    }, (kind, point) => { void addPaletteNode(kind, point) })
    return () => { controller.abort(); detach() }
  }, [editingLayout, path, busy, canvasStructure, nativePropertiesChanged])
  const post = (body: unknown): RequestInit => ({
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
    body: JSON.stringify(body),
  })

  async function createDraft(values: DraftIdentity) {
    if (!environment || busy) return
    const identity = { name: values.name.trim(), model_name: values.model_name.trim() }
    const key = JSON.stringify(['create', environment, identity])
    const id = pending?.key === key ? pending.id : crypto.randomUUID()
    setPending({ key, id })
    setBusy(true)
    setCreateError(undefined)
    try {
      const next = await request<Draft>('/environments/' + encodeURIComponent(environment) + '/workflows',
        post({ ...identity, graph: initialApprovalGraph, request_id: id }))
      setRows(current => [...(current ?? []).filter(row => row.id !== next.id), next]
        .sort((left, right) => left.name.localeCompare(right.name, 'zh-CN')))
      openDraft(next)
      setCreating(false)
      setPending(undefined)
      void message.success('已创建审批草稿')
    } catch (error) {
      setCreateError((error as Error).message)
    } finally {
      setBusy(false)
    }
  }

  function changeTab(tab: string) {
    setActiveTab(tab)
    if (tab === 'history' && !history && path) {
      void perform(async () => setHistory(await request<DraftHistory[]>(path + '/revisions')))
    }
  }

  function preparePublication() {
    if (!draft || !path) return
    if (!mapping) {
      void message.warning(mappingError ? '请先重试加载模型字段和审批角色目录。' : '正在加载模型字段和审批角色目录。')
      return
    }
    void perform(async () => {
      const status = await request<PublicationStatus>(path + '/publication-status?revision=' + draft.revision)
      setPublishError(undefined)
      setPublishConflict(false)
      setPublication({ ...status, request_id: crypto.randomUUID() })
    })
  }

  async function confirmPublication() {
    if (!publication || !path || publishing) return
    setPublishing(true)
    setPublishError(undefined)
    try {
      const issued = await request<{ revision: number; snapshot_id: number }>(path + '/publish', post({
        revision: publication.revision,
        expected_active_revision: publication.active_revision,
        request_id: publication.request_id,
      }))
      setReceipt(issued)
      setPublication(undefined)
    } catch (error) {
      setPublishError((error as Error).message)
      setPublishConflict(error instanceof RequestError && error.status === 409)
    } finally {
      setPublishing(false)
    }
  }

  function restore() {
    if (!draft || !path || !comparison) return
    void perform(async () => {
      const key = JSON.stringify(['restore', draft.id, draft.revision, comparison.revision])
      const id = pending?.key === key ? pending.id : crypto.randomUUID()
      setPending({ key, id })
      show(await request<Draft>(path + '/restore', post({
        expected_revision: draft.revision, source_revision: comparison.revision, request_id: id,
      })))
      setActiveTab('canvas')
      setPending(undefined)
      void message.success('已恢复为新修订')
    })
  }

  async function getNativeSelection(point?: CanvasPoint) {
    const frame = canvasFrame.current?.contentWindow
    if (!frame || !path) throw new Error('画布尚未就绪。')
    const { revision, cells, point: position } = await readCanvasSelection(frame, point)
    const base = await request<Draft>(path + '?revision=' + revision)
    const ids = new Set(cells)
    const nodes = base.graph.nodes.filter(node => ids.has(canvasCellId('node', node.id)))
    const edges = base.graph.edges.filter(edge => ids.has(canvasCellId('edge', edge.id)))
    return { base, nodes, edges, position }
  }

  function addPaletteNode(kind: PaletteKind, point?: CanvasPoint) {
    return perform(async () => {
      const { base, position } = await getNativeSelection(point)
      if (point && (!position || !Number.isFinite(position.x) || !Number.isFinite(position.y)))
        throw new Error('无法定位放置位置，请刷新画布后重试。')
      await persistCanvasStructure({ base, mode: 'node', nodeKind: kind, position, id: crypto.randomUUID() })
    })
  }

  function handOffCanvas() {
    if (!path) return
    void perform(async () => {
      setSelectionId(undefined)
      const { base, nodes, edges } = await getNativeSelection()
      if (!nodes.length && !edges.length) throw new Error('请在画布上选择节点或连线。')
      const selection = await request<{ selection_id: string }>(path + '/selections', post({
        expected_revision: base.revision, node_ids: nodes.map(node => node.id), edge_ids: edges.map(edge => edge.id),
      }))
      setSelectionId(selection.selection_id)
    })
  }

  function openNativeProperties() {
    void perform(async () => {
      const { base, nodes, edges } = await getNativeSelection()
      if (nodes.length === 1 && !edges.length) {
        setNativeProperties({ base, kind: 'node', node: nodes[0] })
      } else if (edges.length === 1 && !nodes.length) {
        setNativeProperties({ base, kind: 'edge', edge: edges[0] })
      } else {
        throw new Error('请选择一个节点或一条连线。')
      }
    })
  }

  function updateNativeEdge(changes: Partial<ApprovalEdge>) {
    setNativePropertiesChanged(true)
    setNativeProperties(current => current?.kind === 'edge'
      ? { ...current, edge: { ...current.edge, ...changes } } : current)
  }

  function saveNativeProperties() {
    if (!path || !nativeProperties || busy) return
    const edit = nativeProperties
    if (edit.kind === 'edge') {
      const source = edit.base.graph.nodes.find(node => node.id === edit.edge.source)
      if (!source || !canAcceptOutgoingEdge(edit.base.graph, source, edit.edge.id)) {
        void perform(async () => { throw new Error('该节点已没有可用出口，请选择其他连线起点。') })
        return
      }
    }
    const graph = edit.kind === 'node'
      ? { ...edit.base.graph, nodes: edit.base.graph.nodes.map(node => node.id === edit.node.id
        ? { ...edit.node, label: edit.node.label?.trim() || null,
          ...(edit.node.kind === 'approval' ? { assignee_ref: edit.node.assignee_ref?.trim() || null } : {}) } : node) }
      : { ...edit.base.graph, edges: saveNativeEdge(edit.base.graph, edit.edge) }
    if (JSON.stringify(graph) === JSON.stringify(edit.base.graph)) {
      setNativeProperties(undefined)
      setNativePropertiesChanged(false)
      return
    }
    void perform(() => persistCanvasGraph(edit.base, graph))
  }

  function saveNativeEdge(graph: ApprovalGraph, edited: ApprovalEdge) {
    const original = graph.edges.find(edge => edge.id === edited.id)
    const sourceKind = graph.nodes.find(node => node.id === edited.source)?.kind
    const siblings = graph.edges.filter(edge => edge.source === edited.source && edge.id !== edited.id)
    const nextPriority = Math.max(0, ...siblings.map(edge => edge.priority ?? 0)) + 1
    const edges = graph.edges.map(edge => {
      if (edge.id === edited.id) {
        return { ...edited,
          rule_group: sourceKind === 'condition' && !edited.default ? edited.rule_group ?? null : null,
          rule: sourceKind === 'condition' && !edited.default
            ? edited.rule_group ? null : { ...(edited.rule ?? emptyCanvasRule), field: edited.rule?.field.trim() ?? '' } : null,
          additional_rules: sourceKind === 'condition' && !edited.default && !edited.rule_group ? edited.additional_rules ?? [] : [],
          rule_logic: sourceKind === 'condition' && !edited.default ? edited.rule_logic ?? 'and' : 'and',
          priority: sourceKind === 'condition' && !edited.default ? edited.priority ?? nextPriority : null,
        }
      }
      if (edge.source !== edited.source) return edge
      if (sourceKind === 'approval' && edge.decision === edited.decision && original?.source === edited.source
        && original.decision !== edited.decision) return { ...edge, decision: original.decision }
      if (sourceKind === 'condition' && edited.default && edge.default) return { ...edge, default: false,
        priority: edited.priority ?? nextPriority, rule: edited.rule_group ? null : edited.rule ?? emptyCanvasRule,
        additional_rules: edited.rule_group ? [] : edited.additional_rules ?? [],
        rule_logic: edited.rule_logic ?? 'and', rule_group: edited.rule_group ?? null }
      return edge
    })
    return sourceKind === 'condition' ? swapConditionPriority(edges, original, edited) : edges
  }

  async function persistCanvasGraph(base: Draft, graph: ApprovalGraph) {
      const key = JSON.stringify([base.id, base.revision, graph])
      const id = pending?.key === key ? pending.id : crypto.randomUUID()
      setPending({ key, id })
      const next = await request<Draft>(path + '/draft', post({
        graph, expected_revision: base.revision, request_id: id,
      }))
      show(next)
      setCanvasMode('layout')
      setPending(undefined)
      void message.success(`已保存 r${next.revision}`)
  }

  function openCanvasStructure(mode: CanvasStructure['mode'] | 'reconnect' | 'delete') {
    void perform(async () => {
      const { base, nodes, edges } = await getNativeSelection()
      const selectedEdge = nodes.length === 0 && edges.length === 1 ? edges[0] : undefined
      if (mode === 'delete') {
        if (nodes.length + edges.length !== 1 || nodes[0]?.kind === 'start') throw new Error('请选择一条连线或一个可删除的节点。')
        const id = nodes[0]?.id
        const graph = { ...base.graph, nodes: base.graph.nodes.filter(node => node.id !== id),
          edges: base.graph.edges.filter(edge => edge.id !== selectedEdge?.id && edge.source !== id && edge.target !== id) }
        modal.confirm({ title: id ? '删除节点及其连线' : '删除连线', okText: '删除',
          okButtonProps: { danger: true }, onOk: () => perform(() => persistCanvasGraph(base, graph)) })
        return
      }
      if ((mode === 'insert' || mode === 'reconnect') && !selectedEdge) throw new Error('请在画布中选择一条连线。')
      setCanvasStructure({
        base, mode: mode === 'reconnect' ? 'connect' : mode, edge: mode === 'connect' ? undefined : selectedEdge,
        source: mode === 'reconnect' ? selectedEdge?.source : nodes[0]?.id,
        target: mode === 'reconnect' ? selectedEdge?.target : nodes[1]?.id,
        nodeKind: 'approval', id: crypto.randomUUID(),
      })
    })
  }

  async function persistCanvasStructure(edit: CanvasStructure) {
    const graph = edit.base.graph
    if (edit.mode === 'connect') {
      const source = graph.nodes.find(node => node.id === edit.source)
      const target = graph.nodes.find(node => node.id === edit.target)
      if (!source || !target || source.id === target.id || target.kind === 'start' ||
        isEndNode(source.kind)) return
      const existing = edit.edge
      if (existing?.source === source.id && existing.target === target.id) {
        setCanvasStructure(undefined)
        return
      }
      if (!canAcceptOutgoingEdge(graph, source, existing?.id))
        throw new Error('该节点已没有可用出口，请选择其他连线起点。')
      const updated = reconnectEdge(graph, existing, source, target, edit.id)
      const edges = existing ? graph.edges.map(edge => edge.id === existing.id ? updated : edge) : [...graph.edges, updated]
      await persistCanvasGraph(edit.base, { ...graph, edges })
      return
    }
    const id = 'node-' + edit.id
    const position = (nodeId?: string) => {
      const index = graph.nodes.findIndex(node => node.id === nodeId)
      return graph.nodes[index]?.position ?? { x: 40 + index % 4 * 180, y: 40 + Math.floor(index / 4) * 120 }
    }
    const insert = edit.mode === 'insert' ? edit.edge : undefined
    const from = position(insert?.source)
    const to = position(insert?.target)
    const kind = edit.nodeKind ?? 'approval'
    if (hasBoundaryNode(graph, kind)) throw new Error(`${nodeKinds[kind]}节点只能有一个。`)
    const node: ApprovalNode = { id, kind, label: nodeKinds[kind], ...(kind === 'approval' ? { assignee_ref: 'approvers' } : {}),
      position: edit.position ?? (insert ? { x: (from.x + to.x) / 2, y: (from.y + to.y) / 2 + 70 }
        : { x: 40, y: Math.max(0, ...graph.nodes.map(node => position(node.id).y)) + 100 }) }
    const edges = insert ? [
      ...graph.edges.map(edge => edge.id === insert.id ? { ...edge, target: id } : edge),
      { id: 'edge-' + edit.id, source: id, target: insert.target, ...newBranch(graph, node) },
    ] : graph.edges
    await persistCanvasGraph(edit.base, { ...graph, nodes: [...graph.nodes, node], edges })
  }

  function finishNativeEdit() {
    const frame = canvasFrame.current?.contentWindow
    if (!frame || !path || nativePropertiesChanged) return
    void perform(async () => {
      await readCanvasSelection(frame)
      show(await request<Draft>(path))
    })
  }

  const selection = draft && selectionId && <Typography.Text copyable={{ text: JSON.stringify({
    workflow_id: draft.id, selection_id: selectionId,
  }) }}>选区 {selectionId}</Typography.Text>
  const edgeProperties = nativeProperties?.kind === 'edge' ? nativeProperties : undefined
  const selectedEdge = edgeProperties?.edge
  const selectedConditionGroup: ApprovalRuleGroup = selectedEdge?.rule_group ?? {
    kind: 'group',
    logic: selectedEdge?.rule_logic ?? 'and',
    conditions: selectedEdge?.rule ? [selectedEdge.rule, ...(selectedEdge.additional_rules ?? [])] : [emptyCanvasRule],
  }

  function updateNativeConditionGroup(group: ApprovalRuleGroup) {
    updateNativeEdge({ rule_group: group, rule: null, additional_rules: [] })
  }
  const selectedSourceKind = edgeProperties?.base.graph.nodes.find(node => node.id === selectedEdge?.source)?.kind

  return <PageContainer title="WKF">
    <div className="approval-workbench">
      <Card size="small">
        <div className="approval-picker">
          <label htmlFor="approval-environment">审批环境</label>
          <Select id="approval-environment" placeholder="请选择环境" value={environment} options={environments}
            fieldNames={{ value: 'id', label: 'name' }} disabled={busy || editingLayout}
            onChange={id => {
              setEnvironment(id)
              setRows(undefined)
              setListError(undefined)
              setDraft(undefined)
              setDraftLink()
            }} />
          <label htmlFor="approval-workflow">审批草稿</label>
          <Select id="approval-workflow" showSearch optionFilterProp="label" placeholder="选择草稿"
            value={draft?.id} loading={Boolean(environment && !rows && !listError)}
            disabled={!rows?.length || busy || editingLayout}
            options={rows?.map(row => ({ value: row.id, label: `${row.name} · r${row.current_revision}` }))}
            onChange={id => void perform(async () =>
              openDraft(await request<Draft>('/workflows/' + encodeURIComponent(id))))} />
          <Button type="primary" disabled={!rows || busy || editingLayout}
            onClick={() => {
              createForm.resetFields()
              setCreateError(undefined)
              setCreating(true)
            }}>新建草稿</Button>
        </div>
        {listError && <Alert className="approval-list-error" type="error" showIcon message="审批草稿列表加载失败"
          description={listError} action={<Button size="small" onClick={() => setListVersion(value => value + 1)}>重试</Button>} />}
      </Card>

      {!draft && !listError && <Card>
        {busy || (environment && !rows) ? <Spin /> : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={environment ? (rows?.length ? '选择一份草稿开始编排' : '此环境暂无审批草稿') : '选择审批环境后查看草稿'} />}
      </Card>}

      {draft && path && <Card className="approval-editor">
        <div className="approval-editor-header">
          <div>
            <Typography.Title level={4}>{draft.name}</Typography.Title>
            <Space size={[8, 4]} wrap>
              <Tag color="blue">r{draft.revision}</Tag>
              <Typography.Text type="secondary">{draft.model_name}</Typography.Text>
            </Space>
          </div>
          <Dropdown trigger={['click']} disabled={busy || editingLayout} menu={{
            items: [
              { key: 'copy-link', label: '复制审批链接', icon: <LinkOutlined />, onClick: () => void copyDraftLink(draft.id) },
              { key: 'refresh', label: '读取最新修订', onClick: () => void perform(async () => {
                show(await request<Draft>(path))
                if (activeTab === 'history') setActiveTab('canvas')
              }) },
              { key: 'publish', label: '发布修订', disabled: mappingLoading || !mapping,
                onClick: preparePublication },
            ],
          }}><Button type="text" icon={<MoreOutlined />} aria-label="更多流程操作" title="更多流程操作" /></Dropdown>
        </div>
        {receipt && <Alert type="success" showIcon
          message={`r${receipt.revision} 已发布，Odoo 快照 #${receipt.snapshot_id}`} />}
        {mappingError && <Alert type="error" showIcon message="模型字段和审批角色目录加载失败"
          description={mappingError} action={<Button size="small" onClick={() => setMappingVersion(value => value + 1)}>重试</Button>}
          style={{ marginBottom: 12 }} />}

        <Tabs activeKey={activeTab} onChange={changeTab} items={[
          {
            key: 'canvas', label: '流程画布', disabled: busy && activeTab !== 'canvas',
            children: !draft.canvas_path ? <Alert type="warning" message="draw.io 画布资源尚未安装" /> : <div className="approval-panel">
              <Space wrap>
                <Button type="primary" disabled={busy || nativePropertiesChanged} onClick={() => {
                  if (editingLayout) finishNativeEdit()
                  else setCanvasMode('layout')
                }}>{editingLayout ? '完成编辑' : '编辑画布'}</Button>
                {editingLayout && <Button icon={<SettingOutlined />} disabled={busy || nativePropertiesChanged} onClick={openNativeProperties}>属性</Button>}
                {editingLayout && <Dropdown trigger={['click']} menu={{ items: [
                  { key: 'node', label: '新增节点', onClick: () => openCanvasStructure('node') },
                  { key: 'connect', label: '新增连线', onClick: () => openCanvasStructure('connect') },
                  { key: 'reconnect', label: '改接选中连线', onClick: () => openCanvasStructure('reconnect') },
                  { key: 'insert', label: '在线上插入节点', onClick: () => openCanvasStructure('insert') },
                  { key: 'delete', label: '删除选区', danger: true, onClick: () => openCanvasStructure('delete') },
                  { key: 'ai', label: '将选区交给 AI', onClick: handOffCanvas },
                ] }}><Button icon={<MoreOutlined />} disabled={busy || nativePropertiesChanged}>画布操作</Button></Dropdown>}
                <Typography.Text type="secondary">
                  {editingLayout ? '自动保存' : `r${draft.revision} · ${draft.graph.nodes.length} 个节点 · ${draft.graph.edges.length} 条连线`}
                </Typography.Text>
              </Space>
              <div className={editingLayout ? 'approval-canvas-workspace is-editing' : 'approval-canvas-workspace'}>
              {editingLayout && <aside className="approval-native-palette" aria-label="常用节点">
                <Typography.Text strong>常用节点</Typography.Text>
                {canvasNodeTools.map(({ kind, Icon }) => <Button key={kind} type="text" block
                  icon={<Icon />} disabled={busy || nativePropertiesChanged || hasBoundaryNode(draft.graph, kind)}
                  draggable={!busy && !nativePropertiesChanged && !hasBoundaryNode(draft.graph, kind)}
                  onDragStart={event => {
                    event.dataTransfer.setData(nodeDragType, kind)
                    event.dataTransfer.effectAllowed = 'copy'
                  }}
                  onClick={() => void addPaletteNode(kind)}>添加{nodeKinds[kind]}</Button>)}
              </aside>}
              <iframe ref={canvasFrame} className="approval-canvas"
                title={editingLayout ? '审批画布编辑' : '审批画布预览'}
                src={draft.canvas_path + (editingLayout ? '?layout=true' : '')} />
              {editingLayout && <aside className="approval-native-properties" aria-label="画布属性">
                <Typography.Text strong>{nativeProperties?.kind === 'node' ? nodeKinds[nativeProperties.node.kind]
                  : selectedEdge ? '连线属性' : '流程属性'}</Typography.Text>
                {nativeProperties ? (
                <Form layout="vertical" disabled={busy} onFinish={saveNativeProperties}>
                  {nativeProperties.kind === 'node' && <Form.Item label="节点名称" htmlFor="native-node-label">
                    <Input id="native-node-label" maxLength={120} value={nativeProperties.node.label ?? ''}
                      onChange={event => {
                        setNativePropertiesChanged(true)
                        setNativeProperties({ ...nativeProperties, node: { ...nativeProperties.node, label: event.target.value } })
                      }} />
                  </Form.Item>}
                  {nativeProperties.kind === 'node' && nativeProperties.node.kind === 'approval' &&
                    <Form.Item label="审批角色" htmlFor="native-approval-role">
                      {mapping && Object.keys(mapping.roles).length > 0 ? <Select id="native-approval-role"
                        showSearch optionFilterProp="label" allowClear
                        value={nativeProperties.node.assignee_ref ?? undefined}
                        options={[
                          ...(nativeProperties.node.assignee_ref && !Object.hasOwn(mapping.roles, nativeProperties.node.assignee_ref)
                            ? [{ value: nativeProperties.node.assignee_ref, label: `${nativeProperties.node.assignee_ref}（未映射）` }]
                            : []),
                          ...Object.keys(mapping.roles).map(role => ({ value: role, label: role })),
                        ]}
                        onChange={assignee_ref => {
                          setNativePropertiesChanged(true)
                          setNativeProperties({ ...nativeProperties, node: { ...nativeProperties.node, assignee_ref: assignee_ref || null } })
                        }} /> : <Input id="native-approval-role" value={nativeProperties.node.assignee_ref ?? ''}
                        onChange={event => {
                          setNativePropertiesChanged(true)
                          setNativeProperties({ ...nativeProperties, node: { ...nativeProperties.node, assignee_ref: event.target.value } })
                        }} />}
                    </Form.Item>}
                  {edgeProperties && selectedEdge && (['source', 'target'] as const).map(endpoint => {
                    const nodes = edgeProperties.base.graph.nodes
                    return <Form.Item key={endpoint} label={endpoint === 'source' ? '起点' : '终点'} htmlFor={'native-edge-' + endpoint}>
                      <Select id={'native-edge-' + endpoint} value={selectedEdge[endpoint]} showSearch optionFilterProp="label"
                        options={nodes.filter(node => endpoint === 'source'
                          ? node.id !== selectedEdge.target && canAcceptOutgoingEdge(edgeProperties.base.graph, node, selectedEdge.id)
                          : node.id !== selectedEdge.source && node.kind !== 'start')
                          .map(node => ({ value: node.id, label: node.label || `${nodeKinds[node.kind]} · ${node.id}` }))}
                        onChange={id => {
                          if (endpoint === 'target') updateNativeEdge({ target: id })
                          else {
                            const source = nodes.find(node => node.id === id)
                            if (source) updateNativeEdge({ source: id, decision: null, rule: null, additional_rules: [], rule_group: null, default: false, priority: null,
                              ...newBranch(edgeProperties.base.graph, source, selectedEdge.id) })
                          }
                        }} />
                    </Form.Item>
                  })}
                  {selectedEdge && selectedSourceKind === 'approval' && <Form.Item label="审批决定" htmlFor="native-edge-decision">
                    <Select id="native-edge-decision" value={selectedEdge.decision ?? undefined}
                      options={[{ value: 'approve', label: '同意' }, { value: 'reject', label: '驳回' }]}
                      onChange={decision => updateNativeEdge({ decision })} />
                  </Form.Item>}
                  {selectedEdge && selectedSourceKind === 'condition' && <Form.Item>
                    <Checkbox checked={Boolean(selectedEdge.default)}
                      onChange={event => updateNativeEdge({ default: event.target.checked })}>默认分支</Checkbox>
                  </Form.Item>}
                  {selectedEdge && selectedSourceKind === 'condition' && !selectedEdge.default && <>
                    <RuleExpressionEditor expression={selectedConditionGroup} path="root" fields={mapping?.fields}
                      fieldTypes={mapping?.field_types}
                      onChange={expression => updateNativeConditionGroup(expression as ApprovalRuleGroup)} />
                    <Form.Item label="优先级" htmlFor="native-rule-priority">
                      <InputNumber id="native-rule-priority" min={0} precision={0} value={selectedEdge.priority}
                        onChange={priority => updateNativeEdge({ priority })} />
                    </Form.Item>
                  </>}
                  <Space>
                    <Button type="primary" htmlType="submit" disabled={!nativePropertiesChanged || busy} loading={busy}>保存</Button>
                    <Button disabled={busy} onClick={() => {
                      setNativeProperties(undefined)
                      setNativePropertiesChanged(false)
                    }}>关闭</Button>
                  </Space>
                </Form>) : <Descriptions size="small" column={1} items={[
                  { key: 'name', label: '名称', children: draft.name },
                  { key: 'model', label: '模型', children: draft.model_name },
                  { key: 'revision', label: '修订', children: `r${draft.revision}` },
                ]} />}
              </aside>}
              </div>
              {selection}
              {!!(draft.issues?.length || publicationIssues.length) && <details className="approval-canvas-issues">
                <summary>校验问题（{(draft.issues?.length ?? 0) + publicationIssues.length}）</summary>
                <ul>{[...(draft.issues ?? []), ...publicationIssues].map((issue, index) =>
                  <li key={index}>{draft.graph.nodes.find(node => node.id === issue.node_id)?.label
                    || issue.edge_id || issue.node_id || '流程'} · {issue.message}</li>)}</ul>
              </details>}
              <Modal title={canvasStructure?.mode === 'node' ? '新增节点' : canvasStructure?.mode === 'insert'
                ? '在线上插入节点' : canvasStructure?.edge ? '改接连线' : '新增连线'}
                open={!!canvasStructure} okText="保存" cancelText="取消" confirmLoading={busy}
                okButtonProps={{ disabled: canvasStructure?.mode === 'connect' && (!canvasStructure.source || !canvasStructure.target) }}
                onOk={() => { if (canvasStructure && !busy) void perform(() => persistCanvasStructure(canvasStructure)) }}
                onCancel={() => { if (!busy) setCanvasStructure(undefined) }}>
                {canvasStructure && <Form layout="vertical" disabled={busy}>
                  {canvasStructure.mode !== 'connect' && <Form.Item label="节点类型" htmlFor="canvas-node-kind">
                    <Select id="canvas-node-kind" value={canvasStructure.nodeKind}
                      options={canvasNodeTools.map(tool => tool.kind)
                        .filter(kind => canvasStructure.mode === 'insert' ? kind === 'approval' || kind === 'transition'
                          : !hasBoundaryNode(canvasStructure.base.graph, kind))
                        .map(value => ({ value, label: nodeKinds[value] }))}
                      onChange={nodeKind => setCanvasStructure({ ...canvasStructure, nodeKind })} />
                  </Form.Item>}
                  {canvasStructure.mode === 'insert' && canvasStructure.edge && <Typography.Text>{edgeLabel(canvasStructure.edge)}</Typography.Text>}
                  {canvasStructure.mode === 'connect' && (['source', 'target'] as const).map(endpoint => {
                    const other = endpoint === 'source' ? canvasStructure.target : canvasStructure.source
                    return <Form.Item key={endpoint} label={endpoint === 'source' ? '起点' : '终点'} htmlFor={'canvas-' + endpoint}>
                      <Select id={'canvas-' + endpoint} value={canvasStructure[endpoint]} showSearch optionFilterProp="label"
                        options={canvasStructure.base.graph.nodes.filter(node => node.id !== other &&
                          (endpoint === 'source'
                            ? canAcceptOutgoingEdge(canvasStructure.base.graph, node, canvasStructure.edge?.id)
                            : node.kind !== 'start'))
                          .map(node => ({ value: node.id, label: node.label || `${nodeKinds[node.kind]} · ${node.id}` }))}
                        onChange={value => setCanvasStructure({ ...canvasStructure, [endpoint]: value })} />
                    </Form.Item>
                  })}
                </Form>}
              </Modal>
            </div>,
          },
          {
            key: 'trial', label: '试跑', disabled: busy || editingLayout,
            children: <div className="approval-panel">
              <Segmented aria-label="试跑输入方式" value={trialMode} disabled={busy} style={{ justifySelf: 'start' }}
                options={[{ value: 'form', label: '表单输入' }, { value: 'json', label: 'JSON 输入' }]}
                onChange={changeTrialMode} />
              {trialMode === 'json' ? <Input.TextArea aria-label="试跑输入 JSON" className="approval-json" value={example} rows={5}
                spellCheck={false} disabled={busy} onChange={event => { setExample(event.target.value); setResult(undefined) }} />
                : <div className="approval-trial-inputs">
                  {Array.from(trialFields, ([field, rule]) => {
                    const label = rule.field_label || field
                    const current = Object.hasOwn(trialInputs.values ?? {}, field) ? trialInputs.values?.[field] : undefined
                    return <div className="approval-trial-field" key={field}>
                      <label htmlFor={`trial-field-${field}`}>{label}{rule.unit && <span> ({rule.unit})</span>}</label>
                      {rule.value_type === 'boolean'
                        ? <Select id={`trial-field-${field}`} aria-label={label} allowClear disabled={busy}
                          value={typeof current === 'boolean' ? String(current) : undefined}
                          options={[{ value: 'true', label: '是' }, { value: 'false', label: '否' }]}
                          onChange={value => updateTrialInput('values', field, value === undefined ? undefined : value === 'true')} />
                        : <Input id={`trial-field-${field}`} aria-label={label} type={rule.value_type === 'date' ? 'date'
                          : rule.value_type === 'datetime' ? 'datetime-local'
                            : rule.value_type === 'many2one' ? 'number' : undefined}
                          min={rule.value_type === 'many2one' ? 1 : undefined}
                          step={rule.value_type === 'datetime' || rule.value_type === 'many2one' ? 1 : undefined}
                          inputMode={rule.value_type === 'number' ? 'decimal' : rule.value_type === 'many2one' ? 'numeric' : undefined}
                          disabled={busy} value={typeof current === 'string' || typeof current === 'number'
                            ? rule.value_type === 'datetime' ? String(current).replace(' ', 'T').slice(0, 19) : current : ''}
                          onChange={event => updateTrialInput('values', field, event.target.value === '' && ['number', 'many2one'].includes(rule.value_type)
                            ? undefined : event.target.value)} />}
                      {rule.value_type === 'many2one' && <Checkbox disabled={busy} checked={current === false}
                        onChange={event => updateTrialInput('values', field, event.target.checked ? false : undefined)}>
                        关联记录为空
                      </Checkbox>}
                    </div>
                  })}
                  {Array.from(trialRoles, role => <label key={'role:' + role}>审批人 · {role}
                    <Select mode="tags" aria-label={`审批人 · ${role}`} tokenSeparators={[',', '，']} disabled={busy} open={false}
                      value={Object.hasOwn(trialInputs.groups ?? {}, role) ? trialInputs.groups?.[role] : []}
                      onChange={value => updateTrialInput('groups', role, value.length ? value : undefined)} />
                  </label>)}
                  {Array.from(trialNodes, ([id, node]) => {
                    const label = `审批决定 · ${node.label || id}`
                    return <label key={'node:' + id}>{label}
                      <Select aria-label={label} allowClear disabled={busy} placeholder="待决定"
                        value={Object.hasOwn(trialInputs.decisions ?? {}, id) ? trialInputs.decisions?.[id] : undefined}
                        options={[{ value: 'approve', label: '同意' }, { value: 'reject', label: '驳回' }]}
                        onChange={value => updateTrialInput('decisions', id, value)} />
                    </label>
                  })}
                </div>}
              <Space wrap>
                <Button type="primary" disabled={busy} onClick={() => void perform(async () => {
                  setResult(undefined)
                  const input = post(trialMode === 'json' ? JSON.parse(example) : trialInputs)
                  const revisions = comparison ? [comparison.revision, draft.revision] : [draft.revision]
                  setResult(await Promise.all(revisions.map(async revision => {
                    try {
                      return { revision, outcome: await request<TrialOutcome>(path + '/dry-run?revision=' + revision, input) }
                    } catch (error) {
                      return { revision, error: (error as Error).message }
                    }
                  })))
                })}>{comparison ? `试跑 r${comparison.revision} 与 r${draft.revision}` : `试跑 r${draft.revision}`}</Button>
                {draft.graph.nodes.some(node => node.id === 'review' && node.assignee_ref === 'approvers') &&
                  <Button disabled={busy} onClick={() => {
                    const sample = { groups: { approvers: ['demo-user'] }, decisions: { review: 'approve' as const } }
                    if (trialMode === 'json') setExample(JSON.stringify(sample, null, 2))
                    else setTrialInputs(sample)
                    setResult(undefined)
                  }}>填入示例</Button>}
              </Space>
              {result && (() => {
                const difference = trialPathDifference(draft, comparison, result)
                return difference && <Alert type="info" showIcon message="首处分流" description={difference} />
              })()}
              {result && <div className="approval-trial-results">
                {result.map(item => {
                  const { revision } = item
                  if ('error' in item) return <Alert key={revision} showIcon type="error" message={`r${revision} 试跑失败`} description={item.error} />
                  const { outcome } = item
                  const saved = comparison?.revision === revision ? comparison : draft
                  const graph = saved.graph
                  return <Card key={revision} size="small"
                  title={`r${revision}`} extra={<Tag color={trialStatuses[outcome.status].color}>{trialStatuses[outcome.status].label}</Tag>}>
                  {saved.canvas_path && <iframe className="approval-canvas approval-trace-canvas" loading="lazy"
                    title={`r${revision} 试跑路径`} src={saved.canvas_path + '?trace=' + canvasToken(JSON.stringify({
                      edges: outcome.edge_ids, stop: outcome.node_id,
                    }))} />}
                  <Descriptions size="small" column={1} items={[
                    { key: 'node', label: '当前节点', children: outcome.node_id },
                    { key: 'path', label: '经过连线', children: outcome.edge_ids.join(' → ') || '无' },
                    ...[
                      { key: 'candidates', label: '候选人', values: outcome.candidates },
                      { key: 'missing', label: '缺少字段', values: outcome.missing_fields },
                      { key: 'invalid', label: '无效字段', values: outcome.invalid_fields },
                    ].filter(item => item.values.length).map(({ key, label, values }) =>
                      ({ key, label, children: values.join('、') })),
                  ]} />
                  {!!outcome.branches?.length && <details open>
                    <summary>条件判定</summary>
                    {trialBranchDetails(graph, outcome)}
                  </details>}
                </Card>
                })}
              </div>}
            </div>,
          },
          {
            key: 'history', label: '修订历史', disabled: busy || editingLayout,
            children: <div className="approval-panel">
              {!history ? (busy ? <Spin /> : <Button onClick={() => changeTab('history')}>加载修订历史</Button>)
                : history.every(item => item.revision === draft.revision)
                  ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无可对照的历史修订" />
                  : <Space wrap>
                    <Select aria-label="对照修订" placeholder="选择对照修订" disabled={busy}
                      style={{ minWidth: 180 }} value={comparison?.revision}
                      options={history.filter(item => item.revision !== draft.revision).map(item => ({
                        value: item.revision, label: `r${item.revision} · ${item.username}`,
                      }))}
                      onChange={revision => void perform(async () => {
                        setComparison(await request<Draft>(path + '?revision=' + revision))
                        setResult(undefined)
                      })} />
                    {comparison && <>
                      <Button disabled={busy} onClick={() => changeTab('trial')}>试跑两个修订</Button>
                      <Button disabled={busy} onClick={restore}>恢复 r{comparison.revision} 为新修订</Button>
                    </>}
                  </Space>}
              {comparison && <Table rowKey="key" size="small" scroll={{ x: 640 }}
                dataSource={revisionChanges(comparison, draft)} locale={{ emptyText: '两个修订的定义相同' }}
                columns={[
                  { title: '对象', render: (_, row) => `${row.kind === 'nodes' ? '节点' : '连线'} ${row.id}` },
                  { title: '变更', dataIndex: 'action' },
                  { title: `r${comparison.revision}`, dataIndex: 'before', render: value =>
                    value && <pre>{JSON.stringify(value, null, 2)}</pre> },
                  { title: `r${draft.revision}`, dataIndex: 'after', render: value =>
                    value && <pre>{JSON.stringify(value, null, 2)}</pre> },
                ]} />}
            </div>,
          },
        ]} />

        <Modal title="确认发布审批修订" open={Boolean(publication)}
          okText={publishError ? '重试发布' : '确认发布'} cancelText="关闭"
          confirmLoading={publishing} closable={!publishing} keyboard={!publishing} maskClosable={false}
          okButtonProps={{ disabled: publishConflict }}
          cancelButtonProps={{ disabled: publishing }}
          onOk={() => void confirmPublication()} onCancel={() => setPublication(undefined)}>
          {publication && <Descriptions column={1} size="small" items={[
            { key: 'environment', label: '目标环境', children:
              environments.find(item => item.id === publication.environment_id)?.name ?? publication.environment_id },
            { key: 'workflow', label: '流程', children: draft.name },
            { key: 'active', label: '当前生效修订', children:
              publication.active_revision ? `r${publication.active_revision}` : '尚未发布' },
            { key: 'revision', label: '待发布修订', children: `r${publication.revision}` },
          ]} />}
          {publishError && <Alert type="error" showIcon message={publishError} />}
        </Modal>
      </Card>}

      <Modal title="新建审批草稿" open={creating} forceRender okText="创建草稿" cancelText="取消"
        confirmLoading={busy} closable={!busy} keyboard={!busy} maskClosable={false}
        cancelButtonProps={{ disabled: busy }}
        onOk={() => createForm.submit()} onCancel={() => setCreating(false)}>
        {createError && <Alert type="error" showIcon message={createError} />}
        <Form form={createForm} layout="vertical" disabled={busy} onFinish={values => void createDraft(values)}>
          <Form.Item name="name" label="流程名称" rules={[{ required: true, whitespace: true, message: '请输入流程名称' }]}>
            <Input maxLength={120} />
          </Form.Item>
          <Form.Item name="model_name" label="Odoo 模型" rules={[
            { required: true, message: '请输入 Odoo 模型' },
            { pattern: /^[a-z_][a-z0-9_.]*$/, message: '请输入技术模型名，例如 purchase.order' },
          ]}><Input maxLength={80} placeholder="purchase.order" /></Form.Item>
        </Form>
      </Modal>
    </div>
  </PageContainer>
}
