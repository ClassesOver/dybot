import { ScrollTable, SimpleEmpty } from '../platform-ui'
import { useCallback, useEffect, useState } from 'react'
import {
  Alert, App, Button, Card, Checkbox, Descriptions, Drawer, Form, Input, InputNumber, Modal, Popconfirm,
  Segmented, Select, Space, Switch, Tabs, Typography,
} from 'antd'
import { KeyOutlined, ReloadOutlined, SafetyCertificateOutlined, ThunderboltOutlined, UserOutlined } from '@ant-design/icons'
import type { Session } from '../client'
import { request } from '../client'
import { CodeChip, StatusPill } from '../workbench-ui'

type TestbotRole = {
  role: string
  login: string
  password_ref: string
  has_password?: boolean
  credential_mode?: 'environment' | 'encrypted' | 'env_var'
  company_id: number | null
}
type TestbotMember = { username: string; test_case_edit: boolean }
type TestbotConfig = {
  environment_id: string
  write_database: string | null
  default_database?: string | null
  default_login?: string | null
  available_users?: string[]
  roles: TestbotRole[]
  members: TestbotMember[]
}
type ReconciliationItem = {
  run_id: string; batch_id: string; environment_id: string; script_id: string; revision: string
  username: string; created_at: number; physical_database: string | null
  reference: string | null; lease_expires_at: number | null
}

type RoleFormValues = {
  role: string
  login: string
  password_mode: 'environment' | 'custom'
  password?: string
  company_id?: number | null
}

const ROLE_PRESETS: { role: string; label: string }[] = [
  { role: 'default', label: 'default · 默认账号' },
  { role: 'sales', label: 'sales · 销售员' },
  { role: 'buyer', label: 'buyer · 采购员' },
  { role: 'warehouse', label: 'warehouse · 仓管员' },
  { role: 'accountant', label: 'accountant · 财务' },
]

const ROLE_LABELS: Record<string, string> = {
  default: '环境默认',
  sales: '销售员',
  salesperson: '销售员',
  buyer: '采购员',
  purchase: '采购员',
  warehouse: '仓管员',
  accountant: '财务',
}

export function TestbotAdminDrawer({
  environmentId, environmentName, session, open, onClose, initialTab = 'roles-db',
}: {
  environmentId?: string
  environmentName?: string
  session: Session
  open: boolean
  onClose: () => void
  initialTab?: 'roles-db' | 'reconciliations'
}) {
  const { message } = App.useApp()
  const [config, setConfig] = useState<TestbotConfig>()
  const [reconciliations, setReconciliations] = useState<ReconciliationItem[]>([])
  const [loading, setLoading] = useState(false)
  const [mutating, setMutating] = useState(false)
  const [error, setError] = useState<string>()
  const [activeTab, setActiveTab] = useState('roles-db')
  const [editingExistingEncrypted, setEditingExistingEncrypted] = useState(false)
  const [reconcilingRun, setReconcilingRun] = useState<ReconciliationItem>()
  const [dbForm] = Form.useForm<{ physical_database: string }>()
  const [roleForm] = Form.useForm<RoleFormValues>()
  const [memberForm] = Form.useForm<{ username: string; test_case_edit: boolean }>()
  const [reconcileForm] = Form.useForm<{ outcome: string; diagnostic: string; cleanup_ok: boolean }>()

  const passwordMode = Form.useWatch('password_mode', roleForm) ?? 'environment'
  const headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token }

  const refresh = useCallback(async () => {
    if (!environmentId) return
    setLoading(true)
    setError(undefined)
    try {
      const envPath = `/admin/environments/${encodeURIComponent(environmentId)}`
      const [cfg, recs] = await Promise.all([
        request<TestbotConfig>(`${envPath}/testbot-config`),
        request<ReconciliationItem[]>(`${envPath}/testbot-reconciliations`),
      ])
      setConfig(cfg)
      setReconciliations(recs)
      if (cfg.write_database) {
        dbForm.setFieldsValue({ physical_database: cfg.write_database })
      } else if (cfg.default_database) {
        dbForm.setFieldsValue({ physical_database: cfg.default_database })
      }
      if (!roleForm.getFieldValue('role')) {
        const hasDefault = cfg.roles.some(r => r.role === 'default')
        roleForm.setFieldsValue({
          role: hasDefault ? 'sales' : 'default',
          login: hasDefault ? '' : (cfg.default_login || 'admin'),
          password_mode: hasDefault ? 'custom' : 'environment',
          password: '',
          company_id: hasDefault ? 1 : null,
        })
        setEditingExistingEncrypted(false)
      }
    } catch (cause) {
      setError((cause as Error).message)
    } finally {
      setLoading(false)
    }
  }, [dbForm, environmentId, roleForm])

  useEffect(() => {
    if (open && environmentId) {
      setActiveTab(initialTab)
      void refresh()
    }
  }, [environmentId, initialTab, open, refresh])

  async function runAction(fn: () => Promise<void>, successMsg: string) {
    setMutating(true)
    try {
      await fn()
      void message.success(successMsg)
      await refresh()
    } catch (cause) {
      void message.error((cause as Error).message)
    } finally {
      setMutating(false)
    }
  }

  const needsBootstrap = Boolean(
    config && (
      !config.write_database
      || !config.roles.some(r => r.role === 'default')
      || config.members.some(m => !m.test_case_edit)
    ),
  )

  return <Drawer
    className="testbot-admin-drawer"
    title={environmentId ? `测试运维与账号配置 · ${environmentName ?? environmentId}` : '测试运维与账号配置'}
    open={open}
    onClose={onClose}
    width="min(840px, 100%)"
    destroyOnHidden
    extra={<Space size={6}>
      {environmentId && <Button size="small" type={needsBootstrap ? 'primary' : 'default'}
        icon={<ThunderboltOutlined />} loading={mutating}
        onClick={() => void runAction(async () => {
          await request(`/admin/environments/${encodeURIComponent(environmentId)}/testbot-bootstrap`, {
            method: 'POST', headers,
          })
        }, '已自动继承环境数据库、默认测试账号与成员编辑权限')}>
        一键自动初始化
      </Button>}
      <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void refresh()}>刷新</Button>
    </Space>}
  >
    {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} />}
    {needsBootstrap && <Alert type="info" showIcon style={{ marginBottom: 12 }}
      message="检测到当前环境尚未完成全部自动化初始化"
      description="点击右上角「一键自动初始化」，即可自动绑定环境的 Odoo 数据库与默认测试账号，并为成员开启编辑权限，免去手动填写。" />}
    {reconciliations.length > 0 && <Alert type="warning" showIcon style={{ marginBottom: 12 }}
      message={`当前环境存在 ${reconciliations.length} 条待人工对账的写槽锁定运行`}
      description="解封前请在 Odoo 目标库核对对应业务参考号并清理残留单据。"
      action={activeTab !== 'reconciliations' && <Button size="small" onClick={() => setActiveTab('reconciliations')}>查看待核对运行</Button>} />}

    <Tabs size="small" activeKey={activeTab} onChange={setActiveTab} items={[
      {
        key: 'roles-db',
        label: '\u6570\u636e\u5e93\u4fdd\u62a4\u4e0e\u6210\u5458\u6743\u9650',
        children: <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Card size="small" title="Odoo 目标库并发保护">
            <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 10 }}>
              同一数据库同一时间仅运行 1 个写操作测试，防止并发建单互相覆盖。默认自动继承当前环境的 Odoo 数据库名。
            </Typography.Paragraph>
            {config?.write_database ? (
              <Descriptions size="small" column={1} items={[
                { key: 'db', label: '已保护数据库', children: <StatusPill tone="accent" dot={false}>{config.write_database}</StatusPill> },
              ]} />
            ) : <Form form={dbForm} layout="inline" size="small" onFinish={values => {
              if (!environmentId) return
              void runAction(async () => {
                await request(`/admin/environments/${encodeURIComponent(environmentId)}/testbot-database`, {
                  method: 'PUT', headers, body: JSON.stringify(values),
                })
              }, '目标数据库保护已启用')
            }}>
              <Form.Item name="physical_database" rules={[{ required: true, message: '请输入数据库标识' }]}>
                <Input placeholder="如 odoo_staging" maxLength={120} style={{ width: 260 }} />
              </Form.Item>
              <Button size="small" type="primary" htmlType="submit" loading={mutating}>启用保护</Button>
            </Form>}
          </Card>


        </Space>,
      },
      {
        key: 'members',
        label: `编辑授权 (${config?.members.length ?? 0})`,
        children: <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
            <Form form={memberForm} layout="inline" size="small" initialValues={{ test_case_edit: true }}
              onFinish={values => {
                if (!environmentId) return
                void runAction(async () => {
                  await request(
                    `/admin/environments/${encodeURIComponent(environmentId)}/testbot-grants/${encodeURIComponent(values.username.trim())}`,
                    { method: 'PUT', headers, body: JSON.stringify({ test_case_edit: values.test_case_edit }) },
                  )
                  memberForm.resetFields(['username'])
                }, `已更新 ${values.username} 的编辑授权`)
              }}>
              <Form.Item name="username" rules={[{ required: true, message: '请选择或输入用户名' }]}>
                {(config?.available_users?.length ?? 0) > 0 ? (
                  <Select showSearch placeholder="选择系统用户" style={{ width: 190 }}
                    options={(config?.available_users ?? []).map(u => ({ value: u, label: u }))} />
                ) : (
                  <Input placeholder="用户名" style={{ width: 180 }} />
                )}
              </Form.Item>
              <Form.Item name="test_case_edit" valuePropName="checked"><Checkbox>允许编辑用例 / 脚本 / 工作流</Checkbox></Form.Item>
              <Button size="small" type="primary" htmlType="submit" loading={mutating}>保存授权</Button>
            </Form>
            {(config?.members ?? []).some(m => !m.test_case_edit) && environmentId && (
              <Button size="small" disabled={mutating} onClick={() => void runAction(async () => {
                for (const m of config?.members ?? []) {
                  if (!m.test_case_edit) {
                    await request(
                      `/admin/environments/${encodeURIComponent(environmentId)}/testbot-grants/${encodeURIComponent(m.username)}`,
                      { method: 'PUT', headers, body: JSON.stringify({ test_case_edit: true }) },
                    )
                  }
                }
              }, '已为所有环境成员开启编辑权限')}>全部开启编辑权限</Button>
            )}
          </div>
          <ScrollTable<TestbotMember> rowKey="username" size="small" pagination={false} loading={loading}
            dataSource={config?.members ?? []} locale={{ emptyText: <SimpleEmpty description="暂无授权成员" /> }} columns={[
              { title: '用户名', dataIndex: 'username' },
              {
                title: 'Testbot 编辑权限', dataIndex: 'test_case_edit', render: (val, row) => (
                  <Switch size="small" aria-label={`${row.username} 的编辑权限`} checked={val} disabled={mutating} onChange={checked => {
                    if (!environmentId) return
                    void runAction(async () => {
                      await request(
                        `/admin/environments/${encodeURIComponent(environmentId)}/testbot-grants/${encodeURIComponent(row.username)}`,
                        { method: 'PUT', headers, body: JSON.stringify({ test_case_edit: checked }) },
                      )
                    }, `${row.username} 编辑权限已${checked ? '开启' : '关闭'}`)
                  }} />
                ),
              },
            ]} />
        </Space>,
      },
      {
        key: 'reconciliations',
        label: `待核对写槽 (${reconciliations.length})`,
        children: <ScrollTable<ReconciliationItem> rowKey="run_id" size="small" pagination={false} loading={loading}
          dataSource={reconciliations} locale={{ emptyText: <SimpleEmpty description="当前没有待核对的写槽锁定" /> }} columns={[
            { title: '运行 ID', dataIndex: 'run_id', render: v => <CodeChip>{v.slice(0, 12)}…</CodeChip> },
            { title: '脚本', key: 'script', responsive: ['sm'], render: (_, r) => `${r.script_id} @ ${r.revision}` },
            { title: '数据库 / 参考号', key: 'ref', responsive: ['md'], render: (_, r) => `${r.physical_database ?? '—'} · ${r.reference ?? '—'}` },
            { title: '提交人', dataIndex: 'username', responsive: ['sm'] },
            {
              title: '操作', key: 'action', render: (_, r) => (
                <Button size="small" type="primary" onClick={() => {
                  setReconcilingRun(r)
                  reconcileForm.setFieldsValue({ outcome: 'execution_error', diagnostic: '已核对并清理目标库残留单据', cleanup_ok: false })
                }}>在线对账解封</Button>
              ),
            },
          ]} />,
      },
    ]} />

    <Modal className="environment-form-modal" title={reconcilingRun ? `在线对账解封 · ${reconcilingRun.run_id.slice(0, 12)}…` : '在线对账解封'}
      open={Boolean(reconcilingRun)} destroyOnHidden footer={null}
      onCancel={() => setReconcilingRun(undefined)}>
      {reconcilingRun && <Form<{ outcome: string; diagnostic: string; cleanup_ok: boolean }>
        form={reconcileForm} layout="vertical"
        onFinish={values => {
          if (!values.cleanup_ok) {
            void message.error('必须勾选确认已完成 Odoo 目标库残留数据清理')
            return
          }
          void runAction(async () => {
            await request(`/admin/test-runs/${encodeURIComponent(reconcilingRun.run_id)}/reconcile`, {
              method: 'POST', headers,
              body: JSON.stringify({
                outcome: values.outcome,
                cleanup_ok: true,
                diagnostic: values.diagnostic?.trim() || 'operator_reconciled',
              }),
            })
            setReconcilingRun(undefined)
          }, '写槽已解封并归档对账结论')
        }}>
        <Alert type="warning" showIcon style={{ marginBottom: 12 }}
          message={`目标数据库：${reconcilingRun.physical_database ?? '—'} · 业务引用：${reconcilingRun.reference ?? '—'}`} />
        <Form.Item name="outcome" label="对账终态" rules={[{ required: true }]}>
          <Select options={[
            { value: 'execution_error', label: '执行失败（execution_error）' },
            { value: 'timed_out', label: '执行超时（timed_out）' },
            { value: 'cancelled', label: '已取消（cancelled）' },
          ]} />
        </Form.Item>
        <Form.Item name="diagnostic" label="对账说明">
          <Input.TextArea rows={2} maxLength={400} placeholder="说明核对与清理结果" />
        </Form.Item>
        <Form.Item name="cleanup_ok" valuePropName="checked"
          rules={[{ validator: (_, v) => v ? Promise.resolve() : Promise.reject(new Error('请先确认已清理目标库残留数据')) }]}>
          <Checkbox>我已核对目标 Odoo 库并确认对应业务测试数据已清理完毕</Checkbox>
        </Form.Item>
        <Button type="primary" htmlType="submit" loading={mutating}>确认解封写槽</Button>
      </Form>}
    </Modal>
  </Drawer>
}
