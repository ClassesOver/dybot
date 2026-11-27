import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { PageContainer, ProLayout } from '@ant-design/pro-components'
import { Alert, App, Button, Card, ConfigProvider, Descriptions, Form, Input, Select, Space, Spin, Table, Tag, Typography } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import 'antd/dist/reset.css'

type Session = { username: string; csrf_token: string }
type Environment = { id: string; name: string }
type Run = {
  id: string
  username: string
  status: string
  result: { code?: string; uid?: number } | null
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch('/api' + path, init)
  if (!response.ok) {
    const errors: Record<number, string> = {
      401: '请核对用户名和密码，或重新登录。',
      403: '本次操作未获授权。',
      404: '记录不存在或当前账号无权访问。',
      409: '请求编号冲突，请重新提交。',
    }
    throw new Error(errors[response.status] ?? '请求失败，请稍后重试。')
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

type Binding = {
  id: string
  environment_name: string
  enabled: boolean
  revision: number
}

type Category = {
  id: string
  name: string
  services: { id: string; name: string; source: string; bindings: Binding[] }[]
}

function McpCatalog() {
  const [categories, setCategories] = useState<Category[]>()
  const [error, setError] = useState<string>()
  useEffect(() => {
    const controller = new AbortController()
    request<Category[]>('/mcp/catalog', { signal: controller.signal })
      .then(setCategories)
      .catch((error: Error) => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [])
  const rows = categories?.flatMap(category => category.services.flatMap(service =>
    service.bindings.map(binding => ({
      ...binding, category: category.name, service: service.name, source: service.source,
    })),
  ))
  return <PageContainer title="MCP 管理">
    {error && <Alert type="error" message={error} showIcon />}
    <Table rowKey="id" size="middle" loading={!categories && !error} dataSource={rows}
      locale={{ emptyText: '当前账号没有可查看的环境绑定' }} columns={[
        { title: '服务分类', dataIndex: 'category' },
        { title: '服务名称', dataIndex: 'service' },
        { title: '来源', dataIndex: 'source', render: value => value === 'builtin' ? '平台内置' : value },
        { title: '环境', dataIndex: 'environment_name' },
        { title: '绑定编号', dataIndex: 'id' },
        { title: '修订', dataIndex: 'revision', render: value => `r${value}` },
        { title: '状态', dataIndex: 'enabled', render: enabled =>
          <Tag color={enabled ? 'green' : 'default'}>{enabled ? '已启用' : '已停用'}</Tag> },
      ]} />
  </PageContainer>
}

type RunArtifact = { id: string; name: string; size: number; sha256: string }

function RunArtifacts({ runId }: { runId: string }) {
  const [items, setItems] = useState<RunArtifact[]>()
  const [error, setError] = useState<string>()
  const [refresh, setRefresh] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    request<RunArtifact[]>('/runs/' + encodeURIComponent(runId) + '/artifacts', { signal: controller.signal })
      .then(rows => {
        if (!controller.signal.aborted) {
          setItems(rows)
          setError(undefined)
        }
      })
      .catch((error: Error) => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [refresh, runId])
  return <Card size="small" title="运行制品" style={{ marginTop: 16 }}
    extra={<Button type="link" onClick={() => setRefresh(value => value + 1)}>刷新</Button>}>
    {error && <Alert type="error" message={error} showIcon />}
    <Table rowKey="id" size="small" pagination={false} dataSource={items}
      loading={items === undefined && !error} locale={{ emptyText: '暂无制品' }} columns={[
        { title: '文件名', dataIndex: 'name', render: (name, row) =>
          <a href={'/api/artifacts/' + encodeURIComponent(row.id)} download>{name}</a> },
        { title: '大小', dataIndex: 'size', render: size => `${size} B` },
        { title: 'SHA-256', dataIndex: 'sha256', render: sha256 =>
          <Typography.Text code title={sha256}>{sha256.slice(0, 16)}…</Typography.Text> },
      ]} />
  </Card>
}

type TestRun = Omit<Run, 'result'> & {
  environment_id: string
  script_id: string
  revision: string
  result: { result: string; diagnostic: string } | null
}
type TestBatch = { id: string; all_passed: boolean; runs: TestRun[] }
type TestTarget = { environment_id: string; script_id: string; revision: string }

function Testbot({ session, environments }: { session: Session; environments: Environment[] }) {
  const { message } = App.useApp()
  const [batch, setBatch] = useState<TestBatch>()
  const [selected, setSelected] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<{ targets: TestTarget[]; request_id: string }>()
  async function start(targets: TestTarget[]) {
    const payload = pending && JSON.stringify(pending.targets) === JSON.stringify(targets)
      ? pending : { targets, request_id: crypto.randomUUID() }
    setPending(payload)
    setBusy(true)
    try {
      setBatch(await request<TestBatch>('/test-batches', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: JSON.stringify(payload),
      }))
      setSelected(undefined)
      setPending(undefined)
    } catch (error) { void message.error((error as Error).message) }
    finally { setBusy(false) }
  }
  async function find(id: string) {
    setBusy(true)
    try {
      setBatch(await request<TestBatch>('/test-batches/' + encodeURIComponent(id.trim())))
      setSelected(undefined)
    } catch (error) { void message.error((error as Error).message) }
    finally { setBusy(false) }
  }

  return <PageContainer title="业务测试与验收">
    <Space direction="vertical" style={{ width: '100%' }}>
      <Card title="提交测试批次">
        <Form layout="inline" initialValues={{ targets: [{}] }}
          onFinish={({ targets }: { targets: TestTarget[] }) => void start(targets)}>
          <Form.List name="targets">
            {(fields, { add, remove }) => <>
              {fields.map(({ key, name }) => <Space key={key} wrap style={{ marginBottom: 8 }}>
                <Form.Item name={[name, 'environment_id']} label="环境" rules={[{ required: true }]}>
                  <Select style={{ minWidth: 120 }} fieldNames={{ value: 'id', label: 'name' }} options={environments} />
                </Form.Item>
                <Form.Item name={[name, 'script_id']} label="脚本编号" rules={[{ required: true }]}>
                  <Input maxLength={80} />
                </Form.Item>
                <Form.Item name={[name, 'revision']} label="修订" rules={[{ required: true }]}>
                  <Input maxLength={80} />
                </Form.Item>
                {fields.length > 1 && <Button type="link" onClick={() => remove(name)}>移除</Button>}
              </Space>)}
              <Button disabled={fields.length >= 32} onClick={() => add()}>添加环境运行</Button>
            </>}
          </Form.List>
          <Button type="primary" htmlType="submit" loading={busy} style={{ marginLeft: 8 }}>提交批次</Button>
        </Form>
      </Card>
      <Card title="查询测试批次">
        <Form layout="inline" onFinish={({ id }: { id: string }) => void find(id)}>
          <Form.Item name="id" label="批次编号" rules={[{ required: true, whitespace: true }]}>
            <Input />
          </Form.Item>
          <Button htmlType="submit" loading={busy}>查询</Button>
        </Form>
        {batch && <>
          <Space wrap style={{ marginBlock: 16 }}>
            <Typography.Text copyable>{batch.id}</Typography.Text>
            <Tag color={batch.all_passed ? 'green' : 'default'}>
              {batch.all_passed ? '全部通过' : batch.runs.some(run => !run.result) ? '等待结果' : '未全部通过'}
            </Tag>
            <Button type="link" onClick={() => void find(batch.id)}>刷新批次</Button>
          </Space>
          <Table rowKey="id" size="middle" pagination={false} dataSource={batch.runs} columns={[
            { title: '环境', dataIndex: 'environment_id' },
            { title: '脚本', dataIndex: 'script_id' },
            { title: '修订', dataIndex: 'revision' },
            { title: '运行编号', dataIndex: 'id' },
            { title: '结果', render: (_, run) => run.result?.result ?? ({
              test_queued: '等待 Runner', test_running: 'Runner 执行中', awaiting_results: '等待导入执行结果',
            } as Record<string, string>)[run.status] ?? run.status },
            { title: '操作', render: (_, run) =>
              <Button type="link" disabled={!run.result} onClick={() => setSelected(run.id)}>查看报告</Button> },
          ]} />
          {selected && <RunArtifacts key={selected} runId={selected} />}
        </>}
      </Card>
    </Space>
  </PageContainer>
}

function Workbench({ session, logout }: { session: Session; logout: () => void }) {
  const { message } = App.useApp()
  const [environments, setEnvironments] = useState<Environment[]>([])
  const [selection, setSelection] = useState<string>()
  const [run, setRun] = useState<Run>()
  const [page, setPage] = useState('/environments')
  const [token, setToken] = useState<string>()
  const [starting, setStarting] = useState(false)
  const write = (body?: unknown): RequestInit => ({
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
    body: body === undefined ? undefined : JSON.stringify(body),
  })

  useEffect(() => {
    let cancelled = false
    request<Environment[]>('/environments').then(rows => {
      if (cancelled) return
      setEnvironments(rows)
      setSelection(rows[0]?.id)
    }).catch((error: Error) => { if (!cancelled) void message.error(error.message) })
    return () => { cancelled = true }
  }, [message])

  const runId = run?.id
  const active = run?.status === 'queued' || run?.status === 'running'
  useEffect(() => {
    if (!runId || !active) return
    const controller = new AbortController()
    const refresh = async () => {
      try {
        const next = await request<Run>('/runs/' + runId, { signal: controller.signal })
        if (!controller.signal.aborted) setRun(next)
      } catch (error) {
        if (!controller.signal.aborted) {
          controller.abort()
          void message.error((error as Error).message)
        }
      }
    }
    const interval = window.setInterval(() => {
      if (controller.signal.aborted) window.clearInterval(interval)
      else void refresh()
    }, 1500)
    return () => {
      controller.abort()
      window.clearInterval(interval)
    }
  }, [active, message, runId])

  async function startCheck() {
    if (!selection) return
    setStarting(true)
    try {
      setRun(await request<Run>('/environments/' + encodeURIComponent(selection) + '/check',
        write({ request_id: crypto.randomUUID() })))
    } catch (error) {
      void message.error((error as Error).message)
    } finally {
      setStarting(false)
    }
  }

  const labels: Record<string, string> = {
    queued: '排队中', running: '检查中', succeeded: '通过', failed: '失败', not_executed: '未执行',
  }
  const navigation = [
    { path: '/approvals', name: '审批流程编排', disabled: true },
    { path: '/testbot', name: '业务测试与验收' },
    { path: '/plugins', name: '插件研发与发布', disabled: true },
    { path: '/environments', name: '环境管理' },
    { path: '/tokens', name: '个人访问令牌' },
    { path: '/settings', name: '设置', children: [{ path: '/settings/mcp', name: 'MCP 管理' }] },
  ]

  return <ProLayout title="dybot" logo={false} layout="mix"
    route={{ routes: navigation }} location={{ pathname: page }}
    menuItemRender={(item, element) => item.disabled
      ? <span title="待接入">{element}</span>
      : <a href={item.path} onClick={event => {
        event.preventDefault()
        if (item.path !== page) setToken(undefined)
        setPage(item.path ?? '/environments')
      }}>{element}</a>}
    actionsRender={() => [
      <Typography.Text key="account">{session.username}</Typography.Text>,
      <Button key="logout" type="text" onClick={logout}>退出</Button>,
    ]}>
    {page === '/testbot' ? <Testbot session={session} environments={environments} /> : page === '/settings/mcp' ? <McpCatalog /> : page === '/tokens' ? <PageContainer title="个人访问令牌">
      <Card>
        <Space direction="vertical" size="middle">
          <Button type="primary" onClick={async () => {
            try { setToken((await request<{ token: string }>('/tokens', write())).token) }
            catch (error) { void message.error((error as Error).message) }
          }}>签发令牌</Button>
          {token && <Alert type="info" message="请保存令牌。离开后无法再次查看明文。"
            description={<Typography.Text copyable>{token}</Typography.Text>} />}
          <Form<{ token: string }> layout="inline" onFinish={async ({ token: value }) => {
            try {
              await request('/tokens/revoke', write({ token: value.trim() }))
              if (value.trim() === token) setToken(undefined)
              void message.success('撤销请求已处理')
            } catch (error) { void message.error((error as Error).message) }
          }}>
            <Form.Item name="token" rules={[{ required: true }]}><Input.Password placeholder="待撤销令牌" /></Form.Item>
            <Button htmlType="submit">撤销令牌</Button>
          </Form>
        </Space>
      </Card>
    </PageContainer> : <PageContainer title="环境管理">
      <Card title="Odoo 连接检查">
        <Space wrap>
          <Select aria-label="Odoo 环境" placeholder="请选择环境" style={{ minWidth: 220 }}
            value={selection} onChange={setSelection} fieldNames={{ label: 'name', value: 'id' }}
            options={environments} disabled={active || starting} />
          <Button type="primary" loading={starting} disabled={!selection || active} onClick={startCheck}>检查所选环境</Button>
        </Space>
        {run && <Descriptions title="运行结果" column={1} style={{ marginTop: 24 }}>
          <Descriptions.Item label="运行 ID"><Typography.Text copyable>{run.id}</Typography.Text></Descriptions.Item>
          <Descriptions.Item label="发起人">{run.username}</Descriptions.Item>
          <Descriptions.Item label="状态"><Tag color={run.status === 'succeeded' ? 'green' : run.status === 'failed' ? 'red' : 'default'}>
            {labels[run.status] ?? run.status}
          </Tag></Descriptions.Item>
          {run.result?.uid !== undefined && <Descriptions.Item label="Odoo 用户 ID">{run.result.uid}</Descriptions.Item>}
          {run.result?.code && <Descriptions.Item label="诊断代码">{run.result.code}</Descriptions.Item>}
        </Descriptions>}
        {run && !active && <RunArtifacts key={run.id} runId={run.id} />}
      </Card>
    </PageContainer>}
  </ProLayout>
}

function Dybot() {
  const [session, setSession] = useState<Session | null>()
  const [error, setError] = useState<string>()
  const [loading, setLoading] = useState(false)
  const { message } = App.useApp()
  useEffect(() => { request<Session>('/session').then(setSession).catch(() => setSession(null)) }, [])
  if (session === undefined) return <Spin fullscreen />
  if (session) return <Workbench session={session} logout={async () => {
    try {
      await request('/session', { method: 'DELETE', headers: { 'X-CSRF-Token': session.csrf_token } })
      setSession(null)
    } catch (error) { void message.error((error as Error).message) }
  }} />

  return <main style={{ minHeight: '100vh', display: 'grid', placeItems: 'center', background: '#f3f5f8' }}>
    <Card title="登录 dybot" style={{ width: 'min(400px, calc(100% - 32px))' }}>
      {error && <Alert type="error" message={error} style={{ marginBottom: 16 }} />}
      <Form layout="vertical" onFinish={async (values: { username: string; password: string }) => {
        setLoading(true)
        setError(undefined)
        try {
          setSession(await request<Session>('/session', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(values),
          }))
        } catch (error) { setError((error as Error).message) }
        finally { setLoading(false) }
      }}>
        <Form.Item name="username" label="用户名" rules={[{ required: true }]}>
          <Input autoComplete="username" />
        </Form.Item>
        <Form.Item name="password" label="密码" rules={[{ required: true }]}>
          <Input.Password autoComplete="current-password" />
        </Form.Item>
        <Button type="primary" htmlType="submit" loading={loading} block>登录</Button>
      </Form>
    </Card>
  </main>
}

createRoot(document.getElementById('root')!).render(
  <ConfigProvider locale={zhCN} theme={{
    token: { colorPrimary: '#2459a9', borderRadius: 6, fontFamily: 'Inter, system-ui, sans-serif' },
  }}>
    <App><Dybot /></App>
  </ConfigProvider>,
)
