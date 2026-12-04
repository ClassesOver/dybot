import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, Modal, Space, Spin, Typography } from 'antd'
import { ScrollTable } from './platform-ui'

export type TestbotApiRequest = <T>(path: string, init?: RequestInit) => Promise<T>

type RunArtifact = { id: string; name: string; size: number; sha256: string }

const MAX_TEXT_PREVIEW_BYTES = 262_144
const MAX_IMAGE_PREVIEW_BYTES = 2 * 1024 * 1024

function isImageArtifact(name: string): boolean {
  const lower = name.toLowerCase()
  return lower.endsWith('.png') || lower.endsWith('.jpg') || lower.endsWith('.jpeg') || lower.endsWith('.webp')
}

function previewLabel(row: RunArtifact): string | undefined {
  if (isImageArtifact(row.name) && row.size <= MAX_IMAGE_PREVIEW_BYTES) return '查看截图'
  if (row.name === 'pytest.log') return row.size > MAX_TEXT_PREVIEW_BYTES ? '查看日志末尾' : '查看日志'
  if (row.size > MAX_TEXT_PREVIEW_BYTES) return undefined
  if (
    row.name === 'pytest.receipt.json'
    || /^attempt-[a-f0-9]+\.json$/.test(row.name)
    || row.name.endsWith('.junit.xml')
    || row.name.endsWith('.txt')
    || row.name.endsWith('.json')
    || row.name.endsWith('.log')
  ) {
    return '查看内容'
  }
  return undefined
}

function formatTextPreview(name: string, raw: string): string {
  if (!name.endsWith('.json')) return raw
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}

function formatFileSize(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
}

export function RunArtifacts({ runId, request }: { runId: string; request: TestbotApiRequest }) {
  const [items, setItems] = useState<RunArtifact[]>()
  const [error, setError] = useState<string>()
  const [loading, setLoading] = useState(true)
  const [refresh, setRefresh] = useState(0)
  const [preview, setPreview] = useState<{ name: string; text?: string; imageUrl?: string }>()
  const [previewError, setPreviewError] = useState<string>()
  const [previewLoading, setPreviewLoading] = useState(false)
  const previewRequest = useRef<AbortController>()
  const imageUrl = useRef<string>()

  function releasePreview() {
    previewRequest.current?.abort()
    if (imageUrl.current) URL.revokeObjectURL(imageUrl.current)
    imageUrl.current = undefined
  }

  function closePreview() {
    releasePreview()
    setPreview(undefined)
  }

  useEffect(() => {
    releasePreview()
    setPreview(undefined)
    setPreviewError(undefined)
    setPreviewLoading(false)
    return releasePreview
  }, [runId])

  async function showPreview(row: RunArtifact) {
    releasePreview()
    const controller = new AbortController()
    previewRequest.current = controller
    setPreview({ name: row.name })
    setPreviewError(undefined)
    setPreviewLoading(true)
    try {
      const isImg = isImageArtifact(row.name)
      const tailOnly = !isImg && row.name === 'pytest.log' && row.size > MAX_TEXT_PREVIEW_BYTES
      const path = '/api/artifacts/' + encodeURIComponent(row.id) + (tailOnly ? '/tail' : '')
      const response = await fetch(path, { cache: 'no-store', signal: controller.signal })
      if (!response.ok) throw new Error('制品预览读取失败，请关闭窗口后重试')
      if (isImg) {
        const blob = await response.blob()
        if (controller.signal.aborted) return
        imageUrl.current = URL.createObjectURL(blob)
        setPreview({ name: row.name, imageUrl: imageUrl.current })
      } else {
        const text = await response.text()
        if (controller.signal.aborted) return
        setPreview({ name: row.name, text: `${tailOnly ? '[仅显示日志末尾 256 KiB]\n' : ''}${formatTextPreview(row.name, text)}` })
      }
    } catch (cause) {
      if (!controller.signal.aborted) setPreviewError((cause as Error).message)
    } finally {
      if (!controller.signal.aborted) setPreviewLoading(false)
    }
  }
  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setItems(undefined)
    setError(undefined)
    request<RunArtifact[]>('/runs/' + encodeURIComponent(runId) + '/artifacts', { signal: controller.signal })
      .then(rows => {
        if (!controller.signal.aborted) {
          setItems(rows)
          setError(undefined)
        }
      })
      .catch((error: Error) => { if (!controller.signal.aborted) setError(error.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [refresh, request, runId])
  return <Card size="small" title="运行制品" style={{ marginTop: 16 }}
    extra={<Button type="link" loading={loading} onClick={() => { setError(undefined); setRefresh(value => value + 1) }}>刷新</Button>}>
    {error && <Alert type="error" message={error} showIcon action={<Button size="small" onClick={() => { setError(undefined); setRefresh(value => value + 1) }}>重试</Button>} />}
    <ScrollTable rowKey="id" size="small" pagination={false} dataSource={items}
      loading={loading} locale={{ emptyText: error ? '暂时无法读取制品' : '暂无制品' }} columns={[
        { title: '文件名', dataIndex: 'name', render: (name, row) => {
          const action = previewLabel(row)
          return <Space wrap>
            <a href={'/api/artifacts/' + encodeURIComponent(row.id)} download>{name}</a>
            {action && <Button size="small" onClick={() => void showPreview(row)}>{action}</Button>}
          </Space>
        } },
        { title: '大小', dataIndex: 'size', render: (size: number) => formatFileSize(size) },
        { title: 'SHA-256', dataIndex: 'sha256', render: sha256 =>
          <Typography.Text code title={sha256} copyable={{ text: sha256 }}>{sha256.slice(0, 12)}…</Typography.Text> },
      ]} />
    <Modal title={preview?.name ?? '制品预览'} open={preview !== undefined} onCancel={closePreview} footer={null} width={880}>
      {previewError ? <Alert type="error" showIcon message={previewError} /> : previewLoading
        ? <div style={{ display: 'grid', minHeight: 180, placeItems: 'center', gap: 8 }}>
          <Space direction="vertical" align="center" size={8}><Spin /><Typography.Text type="secondary">正在读取制品…</Typography.Text></Space>
        </div>
        : preview?.imageUrl
          ? <div style={{ textAlign: 'center', maxHeight: 560, overflow: 'auto' }}>
            <img src={preview.imageUrl} alt={preview.name} style={{ maxWidth: '100%', borderRadius: 6, border: '1px solid #e2e8f0' }} />
          </div>
          : <pre style={{ maxHeight: 500, overflow: 'auto', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{preview?.text}</pre>}
    </Modal>
  </Card>
}
