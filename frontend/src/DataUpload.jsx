import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, Check, Database, FileText, FolderInput, RefreshCw, UploadCloud, Wifi, X } from 'lucide-react'
import './data.css'

const MAX_FILE_BYTES = 6_000_000
const ACCEPT = '.json,.csv,.txt,.md,.markdown'
const STAT_LABELS = [
  ['products', 'Live products'], ['image_products', 'Photo catalogue'], ['policies', 'Policies'],
  ['edgecases', 'Edge-case Q&A'], ['knowledge_documents', 'Knowledge docs'], ['stored_vectors', 'Stored vectors'],
]
const REPORT_LABELS = {
  products_created: 'Products added', products_updated: 'Products updated', image_products: 'Photo products',
  policies: 'Policies', faqs: 'Policy FAQs', edgecases: 'Edge-case Q&A', knowledge_documents: 'Knowledge docs',
}
const DENSE_LABEL = { ready: 'Vector search ready', indexing: 'Embedding…', unavailable: 'Embedding service unreachable', disabled: 'Keyword search only', not_started: 'Not indexed yet' }

const kb = bytes => bytes > 1e6 ? `${(bytes / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1e3))} KB`

export function DataUpload({ request, notify }) {
  const [status, setStatus] = useState(null)
  const [files, setFiles] = useState([])
  const [check, setCheck] = useState(null)
  const [busy, setBusy] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [report, setReport] = useState(null)
  const [health, setHealth] = useState(null)
  const inputRef = useRef(null)

  const load = useCallback(() => request('/knowledge/data/status').then(setStatus).catch(error => notify(error.message, true)), [request, notify])
  useEffect(() => { load() }, [load])
  const job = status?.job
  const running = job && ['queued', 'running'].includes(job.state)
  useEffect(() => {
    if (!running) return
    const timer = setInterval(load, 1500)
    return () => clearInterval(timer)
  }, [running, load])

  async function addFiles(list) {
    const chosen = []
    for (const file of Array.from(list || [])) {
      if (file.size > MAX_FILE_BYTES) { notify(`${file.name} is larger than 6 MB.`, true); continue }
      chosen.push({ name: file.name, size: file.size, content: await file.text() })
    }
    if (!chosen.length) return
    const next = [...files.filter(f => !chosen.some(c => c.name === f.name)), ...chosen]
    setFiles(next); setReport(null)
    await validate(next)
  }

  async function validate(list) {
    if (!list.length) { setCheck(null); return }
    try {
      setCheck(await request('/knowledge/data/upload', { method: 'POST', body: { files: list.map(({ name, content }) => ({ name, content })), dry_run: true } }))
    } catch (error) { notify(error.message, true) }
  }

  function remove(name) {
    const next = files.filter(f => f.name !== name)
    setFiles(next); validate(next)
  }

  async function run(path, body, success) {
    setBusy(true)
    try {
      const result = await request(path, { method: 'POST', body })
      if (result.imported === false) { setCheck(result); notify('Nothing was imported: fix the highlighted files.', true); return }
      if (result.report) setReport(result.report)
      notify(success)
      if (path.endsWith('/upload')) { setFiles([]); setCheck(null) }
      await load()
    } catch (error) { notify(error.message, true) }
    finally { setBusy(false) }
  }

  async function testConnection() {
    setHealth({ status: 'checking' })
    try { setHealth(await request('/knowledge/data/embedding-health')) }
    catch (error) { setHealth({ status: 'unreachable', reason: error.message }) }
  }

  const errors = Object.fromEntries((check?.errors || []).map(e => [e.file, e.error]))
  const detected = Object.fromEntries((check?.files || []).map(f => [f.file, f]))
  const canUpload = files.length && check && !check.errors.length && !busy && !running
  const percent = job?.total ? Math.round((job.done / job.total) * 100) : (job?.state === 'done' ? 100 : 0)

  return <section className="operations-workspace data-upload">
    <div className="workspace-title"><div><span className="eyebrow">CATALOGUE &amp; KNOWLEDGE DATA</span><h2>Upload once. Searchable in every language.</h2><p>Products, policies, FAQs, edge cases and manuals are validated, chunked and embedded in one step. One invalid file means nothing is written.</p></div><button className="secondary" onClick={load} disabled={busy}><RefreshCw size={14} />Refresh</button></div>

    <div className="data-stats">{STAT_LABELS.map(([key, label]) => <div className="panel data-stat" key={key}><small>{label}</small><strong>{status ? (status.counts[key] ?? 0).toLocaleString() : '—'}</strong></div>)}</div>

    {status?.unfilled_edgecases?.length > 0 && <p className="data-error"><AlertTriangle size={13} />{status.unfilled_edgecases.length} edge-case answer{status.unfilled_edgecases.length > 1 ? 's' : ''} still contain{status.unfilled_edgecases.length > 1 ? '' : 's'} template text in [brackets] ({status.unfilled_edgecases.join(', ')}). Customers asking these are handed to your team until you fill in the real values in edgecase.json and upload it again.</p>}

    <div className="data-grid">
      <div className="panel data-index">
        <div className="data-row"><span className={`live-dot ${status?.dense_status === 'ready' ? '' : 'offline'}`} /><strong>{DENSE_LABEL[status?.dense_status] || 'Loading…'}</strong></div>
        {status?.index && <p className="data-muted">{status.index.documents} documents · {status.index.chunks} chunks · {status.index.reused} reused, {status.index.embedded} newly embedded · {new Date(status.index.built_at).toLocaleString()}</p>}
        {job && <div className={`data-job ${job.state}`}>
          <div className="data-row"><span>{job.stage}</span><span>{job.total ? `${job.done}/${job.total} chunks` : ''}</span></div>
          <div className="data-progress" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent}><i style={{ width: `${percent}%` }} /></div>
          {job.error && <p className="data-error"><AlertTriangle size={13} />{job.error}</p>}
        </div>}
        <div className="button-row">
          <button className="secondary" disabled={busy || running} onClick={() => run('/knowledge/data/reindex', {}, 'Embedding started. Only new or changed chunks are sent.')}><RefreshCw size={13} />Embed new &amp; changed</button>
          <button className="secondary" disabled={busy || running} onClick={() => window.confirm('Re-embed every chunk from scratch? This uses embedding quota.') && run('/knowledge/data/reindex', { force: true }, 'Full re-embedding started.')}>Re-embed everything</button>
        </div>
      </div>
      <div className="panel data-index">
        <div className="data-row"><Wifi size={15} /><strong>Embedding service</strong></div>
        <p className="data-muted">{status ? (status.embedding.enabled ? `${status.embedding.provider} · ${status.embedding.url || 'URL not set'}` : 'Disabled: answers use keyword search') : '…'}</p>
        <p className="data-muted">{status?.embedding.model} · schema {status?.database_schema}</p>
        {status?.embedding.enabled && !status.embedding.configured && <p className="data-error"><AlertTriangle size={13} />EMBEDDING_SERVICE_API_KEY is not set.</p>}
        {health && <p className={health.status === 'ready' ? 'data-ok' : 'data-error'}>{health.status === 'checking' ? 'Checking…' : health.status === 'ready' ? <><Check size={13} />Connected</> : <><AlertTriangle size={13} />{health.status}{health.reason ? `: ${health.reason}` : ''}</>}</p>}
        <div className="button-row"><button className="secondary" onClick={testConnection} disabled={!status?.embedding.enabled || health?.status === 'checking'}>Test connection</button></div>
      </div>
    </div>

    <div className={`panel data-drop ${dragging ? 'dragging' : ''}`}
      onDragOver={e => { e.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)}
      onDrop={e => { e.preventDefault(); setDragging(false); addFiles(e.dataTransfer.files) }}>
      <UploadCloud size={28} />
      <strong>Drop files here</strong>
      <p className="data-muted">JSON (products, policies, translations, FAQs, edge cases, photo catalogue) · CSV (products or policies) · TXT / Markdown manuals. Up to 30 files, 6 MB each.</p>
      <button className="secondary" onClick={() => inputRef.current?.click()} disabled={busy}>Choose files</button>
      <input ref={inputRef} type="file" multiple accept={ACCEPT} className="visually-hidden" aria-label="Choose data files" onChange={e => { addFiles(e.target.files); e.target.value = '' }} />
    </div>

    {files.length > 0 && <div className="panel data-files">
      <div className="table-wrap"><table><thead><tr><th>File</th><th>Detected as</th><th>Rows</th><th>Size</th><th /></tr></thead><tbody>
        {files.map(file => <tr key={file.name} className={errors[file.name] ? 'has-error' : ''}>
          <td><FileText size={13} /> {file.name}</td>
          <td>{errors[file.name] ? <span className="data-error"><AlertTriangle size={13} />{errors[file.name]}</span> : detected[file.name]?.label || 'Checking…'}</td>
          <td>{detected[file.name]?.rows ?? ''}</td><td>{kb(file.size)}</td>
          <td><button className="icon-button" aria-label={`Remove ${file.name}`} onClick={() => remove(file.name)}><X size={14} /></button></td>
        </tr>)}
      </tbody></table></div>
      <div className="button-row">
        <button className="primary" disabled={!canUpload} onClick={() => run('/knowledge/data/upload', { files: files.map(({ name, content }) => ({ name, content })), reason: 'Bulk data upload' }, 'Imported. Embedding is running in the background.')}><UploadCloud size={14} />Upload &amp; embed {files.length} file{files.length > 1 ? 's' : ''}</button>
        <button className="secondary" disabled={busy} onClick={() => { setFiles([]); setCheck(null) }}>Clear</button>
      </div>
    </div>}

    <div className="panel data-bundled">
      <div><div className="data-row"><FolderInput size={15} /><strong>Bundled Data folder</strong></div>
        <p className="data-muted">{status?.bundled_files?.join(' · ') || 'No bundled files found'}</p>
        <p className="data-muted">Safe to repeat: products and policies are updated by ID, nothing is deleted, customers and orders are untouched.</p></div>
      <button className="primary" disabled={busy || running || !status?.bundled_files?.length} onClick={() => run('/knowledge/data/import-bundled', undefined, 'Bundled data imported. Embedding started.')}><Database size={14} />Import &amp; embed all</button>
    </div>

    {report && <div className="panel data-report">
      <div className="data-row"><Check size={15} /><strong>Last import</strong></div>
      <div className="data-report-grid">{Object.entries(REPORT_LABELS).filter(([key]) => report[key]).map(([key, label]) => <span key={key}><strong>{report[key]}</strong>{label}</span>)}</div>
      {report.notes?.map(note => <p className="data-muted" key={note}>{note}</p>)}
    </div>}
  </section>
}
