export type ApprovalNode = {
  id: string
  kind: 'start' | 'approval' | 'transition' | 'condition' | 'end' | 'approved' | 'rejected'
  label?: string | null
  position?: { x: number; y: number } | null
  assignee_ref?: string | null
}

export type ApprovalRule = {
  field: string
  field_label?: string | null
  unit?: string | null
  operator: 'eq' | 'ne' | 'lt' | 'le' | 'gt' | 'ge'
  value_type: 'number' | 'text' | 'boolean' | 'date' | 'datetime' | 'many2one'
  value: string | boolean
}

export type ApprovalRuleGroup = {
  kind: 'group'
  logic: 'and' | 'or'
  conditions: (ApprovalRule | ApprovalRuleGroup)[]
}

export type ApprovalEdge = {
  id: string
  source: string
  target: string
  decision?: 'approve' | 'reject' | null
  default?: boolean
  priority?: number | null
  rule?: ApprovalRule | null
  additional_rules?: ApprovalRule[]
  rule_logic?: 'and' | 'or'
  rule_group?: ApprovalRuleGroup | null
}

export type ApprovalGraph = { schema_version: 1; nodes: ApprovalNode[]; edges: ApprovalEdge[] }
export type GraphIssue = { node_id?: string; edge_id?: string; message: string }

export const comparisonSymbols: Record<ApprovalRule['operator'], string> = {
  eq: '=', ne: '≠', lt: '<', le: '≤', gt: '>', ge: '≥',
}

export const nodeKinds: Record<ApprovalNode['kind'], string> = {
  start: '开始', end: '结束', approval: '审批节点', transition: '流转节点', condition: '条件分支', approved: '通过', rejected: '驳回',
}

export const isEndNode = (kind: ApprovalNode['kind']) => kind === 'end' || kind === 'approved' || kind === 'rejected'

export function edgeLabel(edge: ApprovalEdge) {
  if (edge.decision) return edge.decision === 'approve' ? '同意' : '驳回'
  if (edge.default) return '其他情况'
  if (!edge.rule && !edge.rule_group) return edge.id
  const expression = edge.rule_group ?? {
    kind: 'group' as const,
    logic: edge.rule_logic ?? 'and',
    conditions: [edge.rule, ...(edge.additional_rules ?? [])].filter((rule): rule is ApprovalRule => Boolean(rule)),
  }
  return formatRuleExpression(expression)
}

export function conditionRules(edge: ApprovalEdge): ApprovalRule[] {
  const collect = (expression: ApprovalRule | ApprovalRuleGroup): ApprovalRule[] =>
    'field' in expression ? [expression] : expression.conditions.flatMap(collect)
  if (edge.rule_group) return collect(edge.rule_group)
  return [edge.rule, ...(edge.additional_rules ?? [])].filter((rule): rule is ApprovalRule => Boolean(rule))
}

function formatRuleExpression(expression: ApprovalRule | ApprovalRuleGroup): string {
  if ('field' in expression) {
    const value = expression.value_type === 'text' && typeof expression.value === 'string'
      ? JSON.stringify(expression.value) : expression.value
    const field = expression.field_label || expression.field
    const fieldName = /\b(?:AND|OR)\b|[()]/i.test(field) ? JSON.stringify(field) : field
    return `${fieldName} ${comparisonSymbols[expression.operator]} ${value} ${expression.unit ?? ''}`.trim()
  }
  const operator = expression.logic === 'or' ? ' OR ' : ' AND '
  const children = expression.conditions.map(condition =>
    'field' in condition ? formatRuleExpression(condition) : `(${formatRuleExpression(condition)})`)
  return children.join(operator)
}

export function newBranch(graph: ApprovalGraph, source: ApprovalNode, edgeId?: string): Partial<ApprovalEdge> {
  const others = graph.edges.filter(edge => edge.source === source.id && edge.id !== edgeId)
  if (source.kind === 'approval') return {
    decision: others.some(edge => edge.decision === 'approve') ? 'reject' : 'approve',
  }
  if (source.kind === 'condition') {
    if (!others.some(edge => edge.default)) return { default: true }
    return {
      priority: Math.max(0, ...others.map(edge => edge.priority ?? 0)) + 1,
      rule: { field: '', operator: 'ge', value_type: 'number', value: '' },
    }
  }
  return {}
}

export function reconnectEdge(
  graph: ApprovalGraph, existing: ApprovalEdge | undefined,
  source: ApprovalNode, target: ApprovalNode, id: string,
): ApprovalEdge {
  return {
    ...(existing?.source === source.id ? existing : newBranch(graph, source, existing?.id)),
    id: existing?.id ?? 'edge-' + id,
    source: source.id,
    target: target.id,
  }
}

export function swapConditionPriority(
  edges: ApprovalEdge[], previous: ApprovalEdge | undefined, updated: ApprovalEdge,
): ApprovalEdge[] {
  if (!previous || previous.source !== updated.source || previous.default || updated.default
    || previous.priority === updated.priority) return edges
  return edges.map(edge => edge.id !== updated.id && edge.source === updated.source
    && !edge.default && edge.priority === updated.priority
    ? { ...edge, priority: previous.priority } : edge)
}
