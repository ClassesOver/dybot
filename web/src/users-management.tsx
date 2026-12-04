import { useEffect, useState } from 'react'
import { App, Button, Form, Input, Modal, Space, Switch } from 'antd'
import { LockOutlined, PlusOutlined } from '@ant-design/icons'
import { request, type Session } from './client'
import { ActiveStatusPill } from './workbench-ui'
import { PlatformHeader, PlatformTable } from './platform-ui'

type UserRecord = {
  username: string
  active: boolean
  environment_admin: boolean
  environment_count: number
}

export function UsersManagement({ session }: { session: Session }) {
  const [users, setUsers] = useState<UserRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [creating, setCreating] = useState(false)
  const [passwordUser, setPasswordUser] = useState<string>()
  const [form] = Form.useForm()
  const [passwordForm] = Form.useForm()
  const { message } = App.useApp()

  async function loadUsers() {
    setLoading(true)
    try { setUsers(await request<UserRecord[]>('/admin/users')) }
    catch (error) { void message.error((error as Error).message) }
    finally { setLoading(false) }
  }

  useEffect(() => { void loadUsers() }, [])

  async function updateUser(username: string, values: Partial<UserRecord> & { password?: string }, success: string) {
    try {
      await request(`/admin/users/${encodeURIComponent(username)}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify(values),
      })
      void message.success(success)
      await loadUsers()
    } catch (error) { void message.error((error as Error).message) }
  }

  return <section className="tb-page management-page" aria-label="用户管理">
    <PlatformHeader
      title="用户管理"
      icon={<LockOutlined />}
      actions={<Button size="small" type="primary" icon={<PlusOutlined />} onClick={() => setCreating(true)}>新增用户</Button>}
    />
      <PlatformTable<UserRecord> rowKey="username" loading={loading} dataSource={users} scroll={{ x: 640 }} pagination={{ pageSize: 10, hideOnSinglePage: true, showSizeChanger: false }}
        columns={[
          { title: '用户名', dataIndex: 'username', render: (value: string) => <span className="tb-cell-primary">{value}</span> },
          { title: '状态', dataIndex: 'active', width: 104, render: (active: boolean) => <ActiveStatusPill active={active}>{active ? '正常' : '已停用'}</ActiveStatusPill> },
          { title: '环境管理员', dataIndex: 'environment_admin', render: (enabled: boolean, user) => <Switch size="small" checked={enabled} disabled={user.username === session.username && enabled} aria-label={`${user.username} 环境管理员权限`} onChange={value => void updateUser(user.username, { environment_admin: value }, '管理员权限已更新')} /> },
          { title: '已授权环境', dataIndex: 'environment_count', width: 120 },
          { title: '操作', key: 'actions', align: 'right', render: (_: unknown, user) => <Space size={6} wrap>
            <Button type="link" icon={<LockOutlined />} onClick={() => { setPasswordUser(user.username); passwordForm.resetFields() }}>重置密码</Button>
            <Button type="link" disabled={user.username === session.username} onClick={() => void updateUser(user.username, { active: !user.active }, user.active ? '用户已停用' : '用户已启用')}>{user.active ? '停用' : '启用'}</Button>
          </Space> },
        ]} />
    <Modal title="新增用户" open={creating} okText="创建" cancelText="取消" onCancel={() => setCreating(false)} onOk={() => form.submit()} destroyOnClose>
      <Form form={form} layout="vertical" onFinish={async (values: { username: string; password: string; environment_admin: boolean }) => {
        try {
          await request('/admin/users', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token }, body: JSON.stringify(values) })
          void message.success('用户已创建'); setCreating(false); form.resetFields(); await loadUsers()
        } catch (error) { void message.error((error as Error).message) }
      }}>
        <Form.Item name="username" label="用户名" rules={[{ required: true, message: '请输入用户名' }, { pattern: /^[A-Za-z0-9][A-Za-z0-9._@-]*$/, message: '请使用字母、数字、点、下划线、@ 或连字符' }]}><Input maxLength={80} autoComplete="username" /></Form.Item>
        <Form.Item name="password" label="初始密码" rules={[{ required: true, message: '请输入初始密码' }, { min: 12, message: '密码至少需要 12 个字符' }]}><Input.Password autoComplete="new-password" /></Form.Item>
        <Form.Item name="environment_admin" label="环境管理员" valuePropName="checked" initialValue={false}><Switch /></Form.Item>
      </Form>
    </Modal>
    <Modal title={`重置密码 · ${passwordUser ?? ''}`} open={Boolean(passwordUser)} okText="保存" cancelText="取消" onCancel={() => setPasswordUser(undefined)} onOk={() => passwordForm.submit()} destroyOnClose>
      <Form form={passwordForm} layout="vertical" onFinish={(values: { password: string }) => passwordUser && updateUser(passwordUser, values, '密码已重置').then(() => setPasswordUser(undefined))}>
        <Form.Item name="password" label="新密码" rules={[{ required: true, message: '请输入新密码' }, { min: 12, message: '密码至少需要 12 个字符' }]}><Input.Password autoComplete="new-password" /></Form.Item>
      </Form>
    </Modal>
  </section>
}
