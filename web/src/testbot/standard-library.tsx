import { useEffect, useMemo, useState } from 'react'
import { Alert, Empty, Spin, Typography } from 'antd'
import type { TestbotApiRequest } from '../run-artifacts'
import './standard-library.css'

type StandardCase = {
  id: string
  module: string
  role?: string
  priority?: 'P0' | 'P1' | 'P2' | null
  preconditions: string
  steps: string
  expected: string
  assertions: { id: string; expected: unknown }[]
}

type StandardModule = {
  module: string
  name: string
  description: string
  case_count: number
  cases: StandardCase[]
}

export function StandardCaseLibrary({ request }: { request: TestbotApiRequest }) {
  const [modules, setModules] = useState<StandardModule[]>([])
  const [selectedModule, setSelectedModule] = useState<string>()
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string>()

  useEffect(() => {
    const controller = new AbortController()
    request<{ modules: StandardModule[] }>('/test-case-library', { signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted) return
        setModules(result.modules)
        setSelectedModule(current => current ?? result.modules[0]?.module)
      })
      .catch((cause: Error) => {
        if (!controller.signal.aborted) setError(cause.message)
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [request])

  const activeModule = useMemo(
    () => modules.find(item => item.module === selectedModule),
    [modules, selectedModule],
  )

  return <section className="tb-standard-library" aria-label="标准测试用例库">
    <header className="tb-standard-library-head">
      <div>
        <Typography.Title level={4}>标准用例库</Typography.Title>
        <Typography.Text type="secondary">按 Odoo addon 浏览可复用的业务用例</Typography.Text>
      </div>
      <Typography.Text type="secondary">只读</Typography.Text>
    </header>
    {error && <Alert type="error" showIcon message={error} />}
    <Spin spinning={loading}>
      {!loading && modules.length === 0 ? <Empty description="暂无标准用例" /> : (
        <div className="tb-standard-library-layout">
          <nav className="tb-standard-module-list" aria-label="Odoo业务模块">
            {modules.map(item => <button
              key={item.module}
              type="button"
              aria-current={selectedModule === item.module ? 'page' : undefined}
              className={selectedModule === item.module ? 'is-active' : ''}
              onClick={() => setSelectedModule(item.module)}
            >
              <span>{item.module}</span>
              <small>{item.case_count}</small>
            </button>)}
          </nav>
          <div className="tb-standard-module-content">
            {activeModule ? <>
              <div className="tb-standard-module-heading">
                <div>
                  <Typography.Title level={5}>{activeModule.name}</Typography.Title>
                  <Typography.Text type="secondary">{activeModule.module} · {activeModule.description}</Typography.Text>
                </div>
                <span>{activeModule.case_count} 个用例</span>
              </div>
              {activeModule.cases.map(item => <article className="tb-standard-case" key={item.id}>
                <header>
                  <strong>{item.id}</strong>
                  {item.priority && <span className="tb-standard-priority" data-priority={item.priority}>{item.priority}</span>}
                  {item.role && <span>{item.role}</span>}
                </header>
                <dl>
                  <div><dt>前置条件</dt><dd>{item.preconditions || '无'}</dd></div>
                  <div><dt>步骤</dt><dd className="tb-standard-steps">{item.steps}</dd></div>
                  <div><dt>预期结果</dt><dd>{item.expected || '待补充'}</dd></div>
                </dl>
                {item.assertions.length > 0 && <div className="tb-standard-assertions">
                  <span>结构化断言</span>
                  {item.assertions.map(assertion => <code key={assertion.id}>
                    {assertion.id} = {JSON.stringify(assertion.expected)}
                  </code>)}
                </div>}
              </article>)}
            </> : !loading && <Empty description="选择业务模块" />}
          </div>
        </div>
      )}
    </Spin>
  </section>
}
