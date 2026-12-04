import { SimpleEmpty, WorkbenchPanelHeader } from '../platform-ui'
import { Alert, Button, Skeleton, Space, Tooltip, Typography } from 'antd'
import { FolderOpenOutlined, ReloadOutlined } from '@ant-design/icons'
import {
  CoverageBar, StatusPill, executorLabels, formatDurationMs, formatRelativeTime,
  type BatchSummary,
} from './types'

export type ModuleCoverageSummary = { module: string; total: number; ready: number }

export function TestbotOverview({
  recentBatches, recentBatchesLoading, hasMoreRecentBatches, recentBatchesError,
  onRefreshBatches, onLoadMoreBatches,
  environmentNames, onOpenBatch,
  moduleSummary, casesBusy, casesError, onBrowseModule, hasEnvironment,
}: {
  recentBatches: BatchSummary[]
  recentBatchesLoading: boolean
  hasMoreRecentBatches: boolean
  recentBatchesError?: string
  onRefreshBatches: () => void
  onLoadMoreBatches: () => void
  environmentNames: Record<string, string>
  onOpenBatch: (batchId: string) => void
  moduleSummary: ModuleCoverageSummary[]
  casesBusy: boolean
  casesError?: string
  onBrowseModule: (module: string, filter: 'all' | 'needs_expectations') => void
  hasEnvironment: boolean
}) {
  return <div className="tb-overview-bento">
    {/* Left: Full-width Interactive Recent Test Runs Feed */}
    <div className="tb-panel">
      <WorkbenchPanelHeader>
        <div className="tb-panel-title">
          <span>最近测试批次</span>
          <span className="tb-nav-count">{recentBatches.length}</span>
        </div>
        <Button size="small" type="text" icon={<ReloadOutlined />} loading={recentBatchesLoading}
          onClick={onRefreshBatches}>刷新</Button>
      </WorkbenchPanelHeader>

      {recentBatchesError && <div className="tb-panel-body">
        <Alert type="error" showIcon closable message="近期批次读取失败" description={recentBatchesError} />
      </div>}

      {recentBatchesLoading && recentBatches.length === 0 ? (
        <div className="tb-panel-body"><Skeleton active paragraph={{ rows: 4 }} /></div>
      ) : recentBatches.length === 0 ? (
        <div className="tb-panel-body" style={{ paddingBlock: 36 }}>
          <SimpleEmpty description={recentBatchesError ? '暂无可显示的批次' : hasEnvironment ? '暂无测试批次记录' : '当前账号暂无可用测试环境'} />
        </div>
      ) : (
        <div className="tb-feed-list">
          {recentBatches.map(row => {
            const tone = row.cancelling ? 'warn'
              : row.conclusion === 'passed' ? 'passed'
                : row.conclusion === 'reconciling' ? 'warn'
                  : row.conclusion === 'pending' ? 'running'
                    : row.conclusion === 'cancelled' ? 'neutral' : 'failed'
            const label = row.cancelling ? '取消中'
              : row.conclusion === 'passed' ? '全部通过'
                : row.conclusion === 'reconciling' ? '存在待核对'
                  : row.conclusion === 'pending' ? '执行中'
                    : row.conclusion === 'cancelled' ? '已取消' : '未全部通过'

            return <button key={row.id} type="button" className="tb-feed-row" onClick={() => onOpenBatch(row.id)}>
              <div className="tb-feed-identity">
                <strong className="tb-feed-script" title={row.scripts.join('、')}>{row.scripts.join('、') || '测试批次'}</strong>
                <Space size={6} wrap>
                  <span className="tb-rev-chip">{row.id.slice(0, 10)}</span>
                  {row.workflow_id && <StatusPill tone="accent" dot={false}>工作流 r{row.workflow_revision ?? 1}</StatusPill>}
                  {row.source?.trigger === 'schedule' && <StatusPill tone="neutral" dot={false}>定时巡检</StatusPill>}
                  {row.source?.trigger === 'token' && <StatusPill tone="running" dot={false}>CI 令牌</StatusPill>}
                  {row.rerun_of && <StatusPill tone="neutral" dot={false}>
                    {row.rerun_scope === 'unsuccessful' ? '重跑未通过' : '重跑全部'}
                  </StatusPill>}
                </Space>
                <div className="tb-batch-meta" style={{ fontSize: 11.5, color: '#64748b' }}>
                  <Tooltip title={new Date(row.created_at * 1000).toLocaleString()}>
                    <span>{formatRelativeTime(row.created_at)}</span>
                  </Tooltip>
                  {' · '}{row.submitted_by}
                  {row.duration_ms != null ? ` · ${formatDurationMs(row.duration_ms)}` : ''}
                  {row.source?.ref ? ` · ${row.source.ref.replace('refs/heads/', '')}` : ''}
                </div>
              </div>

              <div className="tb-feed-scope">
                {row.environments.map(env => <span key={env} className="tb-pill is-neutral" style={{ fontWeight: 500 }}>
                  {environmentNames[env] ?? env}
                </span>)}
                {row.executors.map(ex => <span key={ex} className="tb-exec-chip">
                  {executorLabels[ex]?.label ?? ex}
                </span>)}
              </div>

              <div className="tb-feed-progress">
                <CoverageBar compact
                  passed={row.counts.passed} failed={row.counts.failed}
                  unverified={row.counts.unverified} pending={row.counts.pending + row.counts.reconciling}
                  cancelled={row.counts.cancelled} />
                <div style={{ fontSize: 11, color: '#64748b', marginTop: 3 }}>
                  {row.counts.passed} / {row.counts.runs} 通过
                </div>
              </div>

              <div className="tb-feed-status">
                <StatusPill tone={tone}>{label}</StatusPill>
              </div>

            </button>
          })}
          {hasMoreRecentBatches && <div style={{ display: 'flex', justifyContent: 'center', padding: 10 }}>
            <Button size="small" loading={recentBatchesLoading} onClick={onLoadMoreBatches}>
              加载更早记录
            </Button>
          </div>}
        </div>
      )}
    </div>

    {/* Right: Module Assertion Readiness */}
    <div className="tb-panel">
      <WorkbenchPanelHeader>
        <div className="tb-panel-title">
          <span>模块断言覆盖与缺口</span>
          <span className="tb-nav-count">{moduleSummary.length}</span>
        </div>
        {hasEnvironment && <Button size="small" type="text" icon={<FolderOpenOutlined />}
          onClick={() => onBrowseModule('ALL', 'all')}>用例库</Button>}
      </WorkbenchPanelHeader>

      {casesBusy && moduleSummary.length === 0 ? (
        <div className="tb-panel-body"><Skeleton active paragraph={{ rows: 3 }} /></div>
      ) : casesError ? (
        <div className="tb-panel-body"><Alert type="error" showIcon message="用例覆盖数据读取失败" description={casesError} /></div>
      ) : moduleSummary.length === 0 ? (
        <div className="tb-panel-body" style={{ paddingBlock: 36 }}>
          <SimpleEmpty description={hasEnvironment ? '当前环境尚未登记业务用例' : '暂无可统计的用例'} />
        </div>
      ) : (
        <div>
          {moduleSummary.map(row => {
            const pct = row.total ? Math.round((row.ready / row.total) * 100) : 0
            const gap = row.total - row.ready
            return <div key={row.module} className="tb-mod-row">
              <div className="tb-mod-row-top">
                <button type="button" className="tb-module-link" onClick={() => onBrowseModule(row.module, 'all')}>
                  {row.module}
                </button>
                <Space size={4}>
                  <Typography.Text strong style={{ fontSize: 12, color: pct === 100 ? '#15803d' : '#b45309' }}>
                    {pct}%
                  </Typography.Text>
                  {gap > 0 && <Button type="link" size="small" danger style={{ paddingInline: 4, fontSize: 12 }}
                    onClick={() => onBrowseModule(row.module, 'needs_expectations')}>缺口 {gap}</Button>}
                </Space>
              </div>
              <CoverageBar compact passed={row.ready} failed={0} unverified={gap} pending={0}
                description={`${row.ready} / ${row.total} 条用例已就绪 · 待补断言 ${gap}`} />
            </div>
          })}
        </div>
      )}
    </div>
  </div>
}
