import { useCallback, useEffect, useState } from 'react'
import {
  Alert, App, Button, Card, Checkbox, Descriptions, Drawer, Empty, Form, Input, InputNumber, Modal, Popconfirm,
  Segmented, Select, Space, Switch, Table, Tabs, Typography,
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
        label: `测试账号与库保护 (${config?.roles.length ?? 0})`,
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

          <Card size="small" title="测试业务账号" extra={
            <div className="tb-quick-chips">
              {ROLE_PRESETS.map(preset => (
                <button key={preset.role} type="button" className="tb-quick-chip" onClick={() => {
                  const existing = config?.roles.find(r => r.role === preset.role)
                  setEditingExistingEncrypted(Boolean(existing?.has_password))
                  roleForm.setFieldsValue({
                    role: preset.role,
                    login: existing?.login ?? (preset.role === 'default' ? (config?.default_login || 'admin') : ''),
                    password_mode: existing
                      ? (existing.credential_mode === 'environment' ? 'environment' : 'custom')
                      : (preset.role === 'default' ? 'environment' : 'custom'),
                    password: '',
                    company_id: existing ? existing.company_id : (preset.role === 'default' ? null : 1),
                  })
                }}>{preset.label}</button>
              ))}
            </div>
          }>
            <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 10 }}>
              默认角色 <code>default</code> 直接复用环境连接账号，普通单角色测试无需额外配置；仅当用例需要模拟多岗位流转（如销售建单 → 采购下单 → 财务审核）时，在此添加对应 Odoo 账号与密码（加密保存）。
            </Typography.Paragraph>

            <Form name="testbot-role" form={roleForm} layout="vertical" size="small"
              initialValues={{ password_mode: 'environment', company_id: null }}
              style={{
                marginBottom: 12, padding: '10px 12px', background: 'var(--tb-surface-muted, #f8fafc)',
                border: '1px solid var(--tb-border, #e2e8f0)', borderRadius: 6,
              }}
              onFinish={values => {
                if (!environmentId) return
                const roleKey = values.role.trim()
                const useEnvPw = values.password_mode === 'environment'
                const trimmedPw = values.password?.trim() || undefined
                if (!useEnvPw && !trimmedPw && !editingExistingEncrypted) {
                  void message.error('请输入该 Odoo 账号的登录密码，或切换为「复用环境密码」')
                  return
                }
                void runAction(async () => {
                  await request(
                    `/admin/environments/${encodeURIComponent(environmentId)}/testbot-roles/${encodeURIComponent(roleKey)}`,
                    {
                      method: 'PUT', headers,
                      body: JSON.stringify({
                        login: values.login.trim(),
                        use_environment_password: useEnvPw,
                        ...(trimmedPw ? { password: trimmedPw } : {}),
                        company_id: values.company_id ?? null,
                      }),
                    },
                  )
                  setEditingExistingEncrypted(false)
                  roleForm.resetFields(['role', 'login', 'password'])
                }, `测试账号「${roleKey}」已保存`)
              }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}>
                <Form.Item name="role" label="岗位代号" style={{ marginBottom: 0 }}
                  rules={[{ required: true, whitespace: true, message: '请输入岗位代号' }]}>
                  <Input placeholder="如 sales / buyer" style={{ width: 135 }} />
                </Form.Item>
                <Form.Item name="login" label="Odoo 登录账号" style={{ marginBottom: 0 }}
                  rules={[{ required: true, whitespace: true, message: '请输入 Odoo 登录名' }]}>
                  <Input prefix={<UserOutlined style={{ color: '#94a3b8' }} />} placeholder="如 sales@company.com" style={{ width: 185 }} />
                </Form.Item>
                <Form.Item name="password_mode" label="密码来源" style={{ marginBottom: 0 }}>
                  <Segmented options={[
                    { value: 'environment', label: '复用环境密码' },
                    { value: 'custom', label: '单独设密码' },
                  ]} />
                </Form.Item>
                {passwordMode === 'custom' && (
                  <Form.Item name="password" label="Odoo 登录密码（加密保存）" style={{ marginBottom: 0, flex: '1 1 180px' }}>
                    <Input.Password
                      prefix={<KeyOutlined style={{ color: '#94a3b8' }} />}
                      maxLength={1024}
                      placeholder={editingExistingEncrypted ? '留空则保留原加密密码' : '输入该账号的登录密码'}
                    />
                  </Form.Item>
                )}
                <Form.Item name="company_id" label="所属公司 ID" style={{ marginBottom: 0 }}>
                  <InputNumber min={1} placeholder="默认" style={{ width: 88 }} />
                </Form.Item>
                <Button size="small" type="primary" htmlType="submit" loading={mutating} icon={<SafetyCertificateOutlined />}>
                  保存账号
                </Button>
              </div>
            </Form>

            <Table<TestbotRole> rowKey="role" size="small" pagination={false} loading={loading}
              dataSource={config?.roles ?? []} locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂未添加测试账号（可点右上角一键自动初始化）" /> }} columns={[
                {
                  title: '岗位角色', dataIndex: 'role', render: (v: string) => (
                    <Space size={6}>
                      <Typography.Text strong>{v}</Typography.Text>
                      {ROLE_LABELS[v] && <StatusPill tone="neutral" dot={false}>{ROLE_LABELS[v]}</StatusPill>}
                    </Space>
                  ),
                },
                { title: 'Odoo 登录账号', dataIndex: 'login', responsive: ['sm'] },
                {
                  title: '登录密码', key: 'cred', responsive: ['md'], render: (_, row) => {
                    if (row.credential_mode === 'encrypted' || row.has_password) {
                      return <StatusPill tone="passed" dot={false}>独立密码（已加密）</StatusPill>
                    }
                    if (row.credential_mode === 'environment' || row.password_ref === 'DYBOT_E2E_ENV_PASSWORD') {
                      return <StatusPill tone="neutral" dot={false}>复用环境默认密码</StatusPill>
                    }
                    return <StatusPill tone="accent" dot={false}>环境变量 · {row.password_ref}</StatusPill>
                  },
                },
                { title: '公司', dataIndex: 'company_id', width: 76, responsive: ['lg'], render: v => v ? `#${v}` : '默认' },
                {
                  title: '操作', key: 'action', width: 110, render: (_, row) => <Space size={0}>
                    <Button size="small" type="link" disabled={mutating} onClick={() => {
                      const isEnvMode = row.credential_mode === 'environment' || row.password_ref === 'DYBOT_E2E_ENV_PASSWORD'
                      setEditingExistingEncrypted(Boolean(row.has_password || row.credential_mode === 'env_var'))
                      roleForm.setFieldsValue({
                        role: row.role,
                        login: row.login,
                        password_mode: isEnvMode ? 'environment' : 'custom',
                        password: '',
                        company_id: row.company_id,
                      })
                      roleForm.scrollToField('login', { focus: true })
                    }}>编辑</Button>
                    <Popconfirm title={`删除测试账号「${row.role}」？`} okText="删除" cancelText="取消"
                      onConfirm={() => {
                        if (!environmentId) return
                        void runAction(async () => {
                          await request(
                            `/admin/environments/${encodeURIComponent(environmentId)}/testbot-roles/${encodeURIComponent(row.role)}`,
                            { method: 'DELETE', headers },
                          )
                        }, `测试账号「${row.role}」已移除`)
                      }}>
                      <Button size="small" type="link" danger disabled={mutating}>删除</Button>
                    </Popconfirm>
                  </Space>,
                },
              ]} />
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
          <Table<TestbotMember> rowKey="username" size="small" pagination={false} loading={loading}
            dataSource={config?.members ?? []} locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无授权成员" /> }} columns={[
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
        children: <Table<ReconciliationItem> rowKey="run_id" size="small" pagination={false} loading={loading}
          dataSource={reconciliations} locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前没有待核对的写槽锁定" /> }} columns={[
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
