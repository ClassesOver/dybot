import { useEffect, useState } from 'react'
import { Alert, Breadcrumb, Button, Input, Select, Table } from 'antd'
import { ArrowUpOutlined, DownloadOutlined, FileTextOutlined, FolderOpenOutlined, FolderOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import { request } from './client'
import { ScrollTable, PlatformHeader, SimpleEmpty } from './platform-ui'
import './project-memory.css'

type Scope = { scope_id: string; project: string; environment_name: string }
type Entry = { name: string; directory: boolean; size: number | null }

function formatSize(size: number) {
  if (size < 1024) return `${size.toLocaleString('zh-CN')} B`
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const unit = Math.min(Math.floor(Math.log2(size) / 10), units.length - 1)
  return `${(size / 1024 ** unit).toLocaleString('zh-CN', { maximumFractionDigits: 1 })} ${units[unit]}`
}

export default function ProjectMemory() {
  const [scopes, setScopes] = useState<Scope[]>([])
  const [{ scope, path }, setLocation] = useState({ scope: '', path: '' })
  const [rows, setRows] = useState<Entry[]>([])
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const [revision, setRevision] = useState(0)
  const [loadingScopes, setLoadingScopes] = useState(true)
  const [loading, setLoading] = useState(false)
  const [scopeError, setScopeError] = useState('')
  const [fileError, setFileError] = useState('')
  const base = '/superpowers/files/' + encodeURIComponent(scope)

  useEffect(() => {
    const controller = new AbortController()
    setLoadingScopes(true)
    setScopeError('')
    request<Scope[]>('/plugin-scopes', { signal: controller.signal })
      .then(items => {
        if (controller.signal.aborted) return
        setScopes(items)
        setLocation(previous => items.some(item => item.scope_id === previous.scope)
          ? previous : { scope: items[0]?.scope_id ?? '', path: '' })
      })
      .catch(reason => { if (!controller.signal.aborted) setScopeError(reason.message) })
      .finally(() => { if (!controller.signal.aborted) setLoadingScopes(false) })
    return () => controller.abort()
  }, [revision])

  useEffect(() => {
    const controller = new AbortController()
    setRows([])
    setFileError('')
    if (!scope) {
      setLoading(false)
      return
    }
    setLoading(true)
    request<Entry[]>(base + '?path=' + encodeURIComponent(path), { signal: controller.signal })
      .then(items => { if (!controller.signal.aborted) setRows(items) })
      .catch(reason => { if (!controller.signal.aborted) setFileError(reason.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [base, path, revision, scope])

  const parts = path ? path.split('/') : []
  const navigate = (scope: string, path: string) => {
    setSearch('')
    setPage(1)
    setLocation({ scope, path })
  }
  const child = (entry: Entry) => [...parts, entry.name].join('/')
  const fileUrl = (entry: Entry) => '/api' + base + '?path=' + encodeURIComponent(child(entry))
  const busy = loadingScopes || loading
  const query = search.trim().toLowerCase()
  const visibleRows = rows.filter(entry => entry.name.toLowerCase().includes(query))
  const folders = rows.filter(entry => entry.directory).length

  return <section className="tb-page management-page file-browser" aria-label="文件浏览">
    <PlatformHeader title="文件浏览" icon={<FolderOpenOutlined />}
      filters={<Select className="file-browser-project" aria-label="项目范围" placeholder="选择项目"
        value={scope || undefined} loading={loadingScopes} showSearch optionFilterProp="label"
        getPopupContainer={trigger => trigger.parentElement ?? document.body}
        onChange={value => navigate(value, '')}
        options={scopes.map(item => ({ value: item.scope_id, label: item.project + ' · ' + item.environment_name }))} />}
      actions={<Button icon={<ReloadOutlined spin={busy} />} disabled={busy} onClick={() => {
        setPage(1)
        setRevision(value => value + 1)
      }}>刷新</Button>} />
    <div className="file-browser-content" aria-busy={busy}>
      {scope && <div className="file-browser-toolbar">
        <div className="file-browser-path">
          {path && <Button icon={<ArrowUpOutlined />} aria-label="返回上一级" title="返回上一级"
            onClick={() => navigate(scope, parts.slice(0, -1).join('/'))} />}
          <Breadcrumb aria-label="当前目录" items={['项目根目录', ...parts].map((name, index) => ({
            key: index, title: index === parts.length
              ? <span aria-current="location"><bdi>{name}</bdi></span>
              : <button type="button" onClick={() => navigate(scope, parts.slice(0, index).join('/'))}><bdi>{name}</bdi></button>,
          }))} />
        </div>
        <Input className="file-browser-search" aria-label="搜索当前目录" placeholder="搜索当前目录"
          prefix={<SearchOutlined />} allowClear value={search} disabled={!!(scopeError || fileError)}
          onChange={event => { setSearch(event.target.value); setPage(1) }} />
      </div>}
      {scopeError || fileError
        ? <div className="file-browser-error"><Alert showIcon type="error" message={scopeError || fileError} /></div>
        : !scope && !busy ? <SimpleEmpty description="暂无可查看的项目" />
          : <>
            <ScrollTable<Entry> className="tb-table-flush file-browser-table" size="small" rowKey="name"
              tableLayout="fixed" loading={busy} dataSource={visibleRows}
              pagination={{
                current: page, onChange: setPage, pageSize: 30, hideOnSinglePage: true, showSizeChanger: false,
              }}
              locale={{ emptyText: busy ? '正在加载…' : <SimpleEmpty description={query ? '没有匹配的文件或文件夹' : '此目录为空'} /> }}
              columns={[
                { title: '名称', dataIndex: 'name', render: (_, entry) => <div className="file-browser-entry">
                  <span className={entry.directory ? 'file-browser-icon is-folder' : 'file-browser-icon'} aria-hidden="true">
                    {entry.directory ? <FolderOutlined /> : <FileTextOutlined />}
                  </span>
                  {entry.directory
                    ? <button type="button" title={entry.name} onClick={() => navigate(scope, child(entry))}><bdi>{entry.name}</bdi></button>
                    : <a target="_blank" rel="noreferrer" href={fileUrl(entry)} title={entry.name}><bdi>{entry.name}</bdi></a>}
                </div> },
                { title: '大小', className: 'file-browser-size', dataIndex: 'size', align: 'right',
                  render: (size: number | null) => size === null ? '—'
                    : <span title={`${size.toLocaleString('zh-CN')} 字节`}>{formatSize(size)}</span> },
                { title: '操作', className: 'file-browser-actions', align: 'center', render: (_, entry) => entry.directory ? null
                  : <Button type="text" size="small" icon={<DownloadOutlined />} href={fileUrl(entry) + '&download=true'}
                    aria-label={`下载 ${entry.name}`} title={`下载 ${entry.name}`} /> },
              ]} />
            {!busy && <div className="file-browser-summary" role="status">
              {query ? `找到 ${visibleRows.length} 项，共 ${rows.length} 项` : `${folders} 个文件夹 · ${rows.length - folders} 个文件`}
            </div>}
          </>}
    </div>
  </section>
}
