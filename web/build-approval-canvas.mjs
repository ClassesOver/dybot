import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join, relative, resolve, sep } from 'node:path'

const revision = '9534a668e3bd53f9c08aa5b8d2d77f409ccd09d4'
const [sourceArg, outputArg] = process.argv.slice(2)
if (!sourceArg || !outputArg) {
  throw new Error('Usage: node web/build-approval-canvas.mjs UPSTREAM_CHECKOUT OUTPUT_DIRECTORY')
}

const source = resolve(sourceArg)
const output = resolve(outputArg)
const git = (...args) => execFileSync('git', args, { cwd: source, encoding: 'utf8' }).trim()
if (git('rev-parse', 'HEAD') !== revision || git('status', '--porcelain')) {
  throw new Error(`Expected a clean upstream checkout at ${revision}`)
}
if (existsSync(output)) throw new Error('Output directory must not already exist')

const upstream = join(source, 'packages', 'mcp-server')
// Upstream resolves dependencies to absolute paths and passes them to import().
const windowsImports = `
import { register } from 'node:module'
register('data:text/javascript,' + encodeURIComponent(\`
  import { pathToFileURL } from 'node:url'
  export function resolve(specifier, context, next) {
    return next(/^[a-z]:/i.test(specifier) ? pathToFileURL(specifier).href : specifier, context)
  }
\`), import.meta.url)
`
const nodeOptions = process.platform === 'win32'
  ? ['--import', 'data:text/javascript,' + encodeURIComponent(windowsImports)]
  : []
const run = script => {
  execFileSync(process.execPath, [...nodeOptions, join(upstream, 'scripts', script)], {
    cwd: source, stdio: 'inherit',
  })
}
const syncPath = join(upstream, 'shell', 'use-mcp-sync.ts')
const originalSync = readFileSync(syncPath)
const syncSource = originalSync.toString('utf8')
const shellPath = join(upstream, 'shell', 'canvas-shell.tsx')
const drawioConfigPath = join(source, 'lib', 'drawio', 'drawio-config.ts')
const bridgePath = join(source, 'lib', 'drawio', 'editor-bridge.ts')
const originalShell = readFileSync(shellPath)
const originalDrawioConfig = readFileSync(drawioConfigPath)
const originalBridge = readFileSync(bridgePath)
const libraries = 'libraries: true,'
const cssStart = 'export const DRAWIO_CSS = `'
const listener = '        const onMessage = (event: MessageEvent) => {'
if (!syncSource.includes(listener) || !originalShell.toString('utf8').includes(libraries)
    || !originalDrawioConfig.toString('utf8').includes(cssStart)) {
  throw new Error('Upstream approval canvas integration changed')
}
try {
  writeFileSync(bridgePath, originalBridge.toString('utf8') + `

export function approvalDropPoint(clientX: number, clientY: number) {
    return ui?.editor?.graph?.getPointForEvent({ clientX, clientY }, false) ?? null
}
`)
  writeFileSync(shellPath, originalShell.toString('utf8').replace(libraries, 'libraries: false,'))
  writeFileSync(drawioConfigPath, originalDrawioConfig.toString('utf8').replace(cssStart, cssStart + `
.geMenubarContainer, .geTabContainer, .geFormatContainer { visibility: hidden !important; }
.geToolbarContainer a.geButton:not([title^="查看"]):not([title^="放大"]):not([title^="缩小"]):not([title^="撤销"]):not([title^="重做"]):not([title^="全屏"]):not([title^="View"]):not([title^="Zoom"]):not([title^="Undo"]):not([title^="Redo"]):not([title^="Fullscreen"]) { display: none !important; }
`))
  writeFileSync(syncPath, syncSource.replace('    finishTyping,', '    approvalDropPoint,\n    finishTyping,').replace(listener, listener + `
            if (window.parent !== window && event.source === window.parent
                && event.origin === location.origin && event.data?.type === "dybot-read-selection") {
                const state = sync.read()
                const ready = state.status === "connected" && state.currentVersion > 0
                    && !state.unsavedEdit && !state.projectionActive
                    && !isMidGesture() && !diagramRef.current.hasPendingLoad()
                const selection = ready ? readSelectionDetails() : null
                window.parent.postMessage({
                    type: "dybot-canvas-selection",
                    requestId: event.data.requestId,
                    revision: state.currentVersion,
                    cells: ready ? (selection?.cells.map(cell => cell.id) ?? []) : null,
                    point: ready && Number.isFinite(event.data.point?.x) && Number.isFinite(event.data.point?.y)
                        ? approvalDropPoint(event.data.point.x, event.data.point.y) : null,
                }, location.origin)
                return
            }
`))
  run('build-shell.mjs')
} finally {
  writeFileSync(syncPath, originalSync)
  writeFileSync(shellPath, originalShell)
  writeFileSync(drawioConfigPath, originalDrawioConfig)
  writeFileSync(bridgePath, originalBridge)
}
run('fetch-drawio.mjs')

mkdirSync(output, { recursive: true })
for (const asset of ['shell', 'drawio']) {
  cpSync(join(upstream, 'dist', asset), join(output, asset), { recursive: true })
}
const shellOutput = join(output, 'shell', 'index.html')
writeFileSync(shellOutput, readFileSync(shellOutput, 'utf8').replace('</head>', `<style>
[data-testid="download"], [data-testid="feedback"], [data-testid="versions-toggle"], [data-testid="theme-toggle"] { display: none !important; }
</style></head>`))
cpSync(join(source, 'LICENSE'), join(output, 'NEXT-AI-DRAW-IO-LICENSE'))

function files(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const path = join(directory, entry.name)
    return entry.isDirectory() ? files(path) : [path]
  })
}

const sha256 = Object.fromEntries(files(output).sort().map(path => [
  relative(output, path).split(sep).join('/'),
  createHash('sha256').update(readFileSync(path)).digest('hex'),
]))
writeFileSync(join(output, 'manifest.json'), JSON.stringify({
  upstream_revision: revision,
  approval_adapter: 3,
  drawio_version: readFileSync(join(output, 'drawio', '.version'), 'utf8').trim(),
  sha256,
}, null, 2) + '\n')
