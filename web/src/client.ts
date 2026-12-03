export type Session = { username: string; csrf_token: string; environment_admin?: boolean }
export type Environment = { id: string; name: string }
export type Run = {
  id: string
  environment_id?: string
  username: string
  status: string
  created_at?: number
  result: { code?: string; uid?: number } | null
}

export class RequestError extends Error {
  constructor(message: string, readonly status: number) { super(message) }
}

function formatValidationDetail(detail: unknown, separator = ' · '): string | undefined {
  if (!Array.isArray(detail)) return undefined
  const formatted = detail
    .map((item: { loc?: string[]; msg?: string }) => [item.loc?.slice(1).join('.'), item.msg].filter(Boolean).join(separator))
    .filter(Boolean)
    .join('；')
  return formatted || undefined
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch('/api' + path, init)
  if (!response.ok) {
    if (path.includes('/test-cases') && [409, 422].includes(response.status)) {
      const body = await response.json().catch(() => ({}))
      if (typeof body.detail === 'string' && body.detail) {
        if (path.endsWith('/test-cases/import') && typeof body.row === 'number') {
          throw new RequestError(`第 ${body.row} 行 · ${body.field} · ${body.detail}`, response.status)
        }
        const prefix = typeof body.field === 'string' && body.field ? `${body.field} · ` : ''
        throw new RequestError(`${prefix}${body.detail}`, response.status)
      }
      const validation = formatValidationDetail(body.detail)
      if (validation) throw new RequestError(validation, response.status)
    }
    if (path.endsWith('/publish') || path.includes('/publication-status?')) {
      const body = await response.json().catch(() => ({}))
      if (response.status === 409 && typeof body.current_revision === 'number') {
        throw new RequestError(`目标库生效版本已变更（${body.current_revision ? 'r' + body.current_revision : '尚未发布'}），请重新核对。`, 409)
      }
      if ([422, 503].includes(response.status) && typeof body.detail === 'string') {
        throw new RequestError(body.detail, response.status)
      }
    }
    if (response.status === 409 && path.startsWith('/workflows/')) {
      const conflict = await response.json().catch(() => ({}))
      if (conflict.current_revision) throw new RequestError(`草稿已更新至 r${conflict.current_revision}，请读取新修订后合并。`, 409)
    }
    if (response.status === 422 && (path.startsWith('/workflows/') || path.endsWith('/workflows'))) {
      const { detail } = await response.json().catch(() => ({}))
      const validation = formatValidationDetail(detail) ?? (typeof detail === 'string' ? detail : undefined)
      if (validation) throw new RequestError(validation, 422)
    }
    if (response.status === 429) {
      const retryAfter = response.headers.get('Retry-After')
      const suffix = retryAfter ? `请在 ${retryAfter} 秒后重试。` : '请稍后重试。'
      throw new RequestError(`操作过于频繁，${suffix}`, 429)
    }
    const errors: Record<number, string> = {
      401: '请核对用户名和密码，或重新登录。',
      403: '本次操作未获授权。',
      404: '记录不存在或当前账号无权访问。',
      409: '请求编号冲突，请重新提交。',
    }
    if (path.startsWith('/admin/') && [400, 404, 409, 422].includes(response.status)) {
      const body = await response.json().catch(() => ({}))
      const detail = body?.detail
      if (detail === 'Environment ID already exists' || (response.status === 409 && path === '/admin/environments')) {
        throw new RequestError('环境 ID 已存在。', response.status)
      }
      if (detail === 'Username already exists') {
        throw new RequestError('该用户名已存在。', response.status)
      }
      if (typeof detail === 'string' && detail) {
        throw new RequestError(detail, response.status)
      }
      const validation = formatValidationDetail(detail)
      if (validation) throw new RequestError(validation, response.status)
    }
    throw new RequestError(errors[response.status] ?? '请求失败，请稍后重试。', response.status)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}
