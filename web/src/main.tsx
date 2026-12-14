import { ClerkProvider, SignInButton, useAuth, UserButton } from '@clerk/react'
import { ArrowRight, AudioLines, BookOpen, CircleHelp, FileText, History, MessageCircle, Mic2, PanelLeftClose, PanelLeftOpen, Plus, Upload } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { apiBase, ApiError, createRequest, type CaptionReport, type Conversation, type Recording, type Request, type WorkspaceMode } from './api'
import { watchSources } from './sourceEvents'
import { uploadMultipart } from './recordingUpload'
import { clearLinkReturn, importLink, linkReturn } from './linkImport'
import { SourceChat } from './SourceChat'
import { SourceLearning } from './SourceLearning'
import { Operations } from './Operations'
import './style.css'

const modes = [
  { name: 'Teach', icon: BookOpen, description: 'Work through the recording one concept at a time.' },
  { name: 'Interview', icon: Mic2, description: 'Practice answering questions about what you watched.' },
  { name: 'Report', icon: FileText, description: 'Find the key points, decisions, and topic flow.' },
  { name: 'Chat', icon: MessageCircle, description: 'Ask a question and see the supporting moments.' },
] as const
type Mode = (typeof modes)[number]['name']
const modeNames: Record<WorkspaceMode, Mode> = { report: 'Report', chat: 'Chat', teach: 'Teach', interview: 'Interview' }

function Brand() {
  return <div className="brand"><span className="brand-mark"><AudioLines size={20} /></span>Video Assistant</div>
}

function Intro() {
  return <div className="intro">
    <span className="intro-icon"><AudioLines size={29} strokeWidth={1.7} /></span>
    <h1>Understand any recording.</h1>
    <p>Turn your video or audio into a lesson, a practice interview, a report, or a conversation.</p>
  </div>
}

function ModePicker({ mode, onChange }: { mode: Mode | null, onChange: (mode: Mode) => void }) {
  return <div className="mode-grid" role="group" aria-label="Choose what to do with a recording">
    {modes.map(({ name, icon: Icon, description }) => (
      <button className="mode" key={name} aria-pressed={mode === name} onClick={() => onChange(name)}>
        <Icon size={19} /><strong>{name}</strong><span>{description}</span>
      </button>
    ))}
  </div>
}

function clock(ms: number) {
  const seconds = Math.floor(ms / 1000)
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

function SourceReports({ conversation, mode, request }: { conversation: string, mode: Mode | null, request: Request }) {
  const [reports, setReports] = useState<CaptionReport[]>([])
  const [file, setFile] = useState<File | null>(null)
  const input = useRef<HTMLInputElement>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [watchError, setWatchError] = useState('')
  const [recordings, setRecordings] = useState<Recording[]>([])
  const [localUploads, setLocalUploads] = useState(false)
  const [objectUploads, setObjectUploads] = useState(false)
  const [uploadProgress, setUploadProgress] = useState<number | null>(null)
  const [download, setDownload] = useState('')
  const [link, setLink] = useState('')
  const [linking, setLinking] = useState(false)
  const [buildingCaption, setBuildingCaption] = useState('')
  const [usage, setUsage] = useState<{ used_seconds: number; limit_seconds: number | null } | null>(null)
  const usageRevision = recordings
    .filter(source => source.state === 'done' || source.state === 'done_partial' || source.state === 'failed')
    .map(source => source.id).join(',')
  const modeKey = mode ? mode.toLowerCase() as WorkspaceMode : null
  const sources = [
    ...reports.map(source => ({ id: source.id, name: source.name, ready: true })),
    ...recordings.filter(recording => !reports.some(source => source.id === recording.id)).map(source => ({
      id: source.id, name: source.name, ready: source.evidence_state !== 'pending',
      opening: source.evidence_state === 'opening',
    })),
  ]
  const path = `/${conversation}/caption-reports`
  const mediaPath = `/${conversation}/recordings`
  useEffect(() => {
    const controller = new AbortController()
    void watchSources(request, `/${conversation}`, controller.signal, snapshot => {
      setLocalUploads(snapshot.local_uploads)
      setObjectUploads(snapshot.object_uploads)
      setRecordings(snapshot.sources)
      setReports(snapshot.caption_reports)
      setWatchError('')
    }, error => {
      setWatchError(error.message)
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        setLocalUploads(false)
        setObjectUploads(false)
        setRecordings([])
        setReports([])
      }
    })
    return () => controller.abort()
  }, [conversation, request])

  useEffect(() => {
    const controller = new AbortController()
    void request<NonNullable<typeof usage>>('/media-usage', { signal: controller.signal })
      .then(setUsage)
      .catch(() => { if (!controller.signal.aborted) setUsage(null) })
    return () => controller.abort()
  }, [request, usageRevision])

  async function upload(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file || !modeKey) return
    setError('')
    setPending(true)
    try {
      const query = new URLSearchParams({ mode: modeKey, name: file.name.slice(-120) })
      const isCaption = /\.(srt|vtt)$/i.test(file.name)
      const options = {
        method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
      }
      if (isCaption) {
        const result = await request<CaptionReport>(`${path}?${query}`, options)
        setReports(rows => rows.some(row => row.id === result.id) ? rows : [...rows, result])
        if (modeKey === 'report') await buildReport(result.id)
      } else if (objectUploads) {
        await uploadMultipart(request, conversation, file, modeKey, setUploadProgress)
      } else {
        const result = await request<Recording>(`${mediaPath}?${query}`, options)
        setRecordings(rows => rows.some(row => row.id === result.id) ? rows : [...rows, result])
      }
      setFile(null)
      if (input.current) input.current.value = ''
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Upload failed. Try again.')
    } finally {
      setPending(false)
      setUploadProgress(null)
    }
  }

  async function attachLink(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!modeKey || !link.trim()) return
    setError('')
    setLinking(true)
    try {
      await importLink(request, conversation, link.trim(), modeKey)
      setLink('')
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Upload the recording or its captions instead.')
    } finally {
      setLinking(false)
    }
  }

  async function buildReport(source: string) {
    setError('')
    setBuildingCaption(source)
    try {
      await request(`${path}/${source}/build`, { method: 'POST' })
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Could not queue the report.')
    } finally {
      setBuildingCaption('')
    }
  }

  async function exportReport(source: Recording, kind: 'pdf' | 'docx' | 'pptx') {
    setError('')
    setDownload(`${source.id}/${kind}`)
    try {
      const file = await request<Blob>(`${mediaPath}/${source.id}/report/${kind}`, {}, 'blob')
      const url = URL.createObjectURL(file)
      const link = document.createElement('a')
      link.href = url
      link.download = `report.${kind}`
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Download failed. Try again.')
    } finally {
      setDownload('')
    }
  }

  return <>
    {modeKey && <form className="composer caption-upload" onSubmit={upload}>
      <label className="upload-label" htmlFor="caption-file"><Upload size={17} /> {localUploads || objectUploads ? 'Add a recording or captions' : 'Add timed captions'}</label>
      <p>{localUploads || objectUploads ? 'Upload audio, video, or a timed caption file.' : 'Upload an SRT or VTT file.'}</p>
      {usage?.limit_seconds && <p>Recording allowance this month · {clock(usage.used_seconds * 1000)} used of {clock(usage.limit_seconds * 1000)} (minutes:seconds).</p>}
      <div className="form-row">
        <input ref={input} id="caption-file" type="file" accept={localUploads || objectUploads ? '.srt,.vtt,audio/*,video/*,.mkv' : '.srt,.vtt'} disabled={pending} onChange={event => setFile(event.target.files?.[0] ?? null)} />
        <button className="primary" disabled={!file || pending} type="submit">{pending ? (uploadProgress === null ? 'Preparing…' : `Uploading ${uploadProgress}%`) : (modeKey === 'report' ? 'Analyse source' : 'Attach source')}</button>
      </div>
    </form>}
    {modeKey && <form className="composer import-form" onSubmit={attachLink}>
      <label htmlFor="source-link">Import a recording link</label>
      <div className="form-row">
        <input id="source-link" type="url" value={link} maxLength={2000} placeholder="https://"
          disabled={linking} onChange={event => setLink(event.target.value)} />
        <button className="secondary" disabled={!link.trim() || linking}>{linking ? 'Connecting…' : 'Import link'}</button>
      </div>
      <p>For YouTube captions or Twitch clips, sign in to an account with access. You can also upload the file.</p>
    </form>}
    {(error || watchError) && <p className="error" role="alert">{error || watchError}</p>}
    {mode && mode !== 'Report' && recordings.some(source => source.state === 'failed') &&
      <ul className="error" aria-label="Recording errors">
        {recordings.filter(source => source.state === 'failed').map(source =>
          <li key={source.id}>{source.name} · {source.error_message ?? 'The recording could not be analysed.'}</li>)}
      </ul>}
    {mode === 'Chat' && <SourceChat conversation={conversation} request={request} sources={sources} />}
    {(modeKey === 'teach' || modeKey === 'interview') &&
      <SourceLearning key={modeKey} conversation={conversation} request={request} sources={sources} mode={modeKey} />}
    {mode === 'Report' && <div className="previews" aria-live="polite">
      {reports.filter(source => !recordings.some(row => row.id === source.id)).map(report => <article className="composer" key={report.id}>
        <h2>{report.name}</h2>
        {report.highlights.length > 0 && <><p>Caption preview · {clock(report.coverage_start_ms)} to {clock(report.coverage_end_ms)}</p>
          <ul>{report.highlights.map(highlight => <li key={highlight}>{highlight}</li>)}</ul></>}
        {mode === 'Report' && <button className="secondary" disabled={Boolean(buildingCaption)}
          onClick={() => void buildReport(report.id)}>Build full report</button>}
      </article>)}
      {recordings.map(recording => <article className="composer" key={recording.id}>
        <h2>{recording.name}</h2>
        {recording.state === 'failed' && <p>{recording.error_message ?? 'The recording could not be analysed.'}</p>}
        {recording.state === 'queued' && <p>Waiting for the local worker.</p>}
        {recording.state === 'running' && <p>Analysing the recording…</p>}
        {!recording.report && (recording.preview ?? reports.find(source => source.id === recording.id && source.highlights.length > 0)) && <>
          {(() => {
            const preview = (recording.preview ?? reports.find(source => source.id === recording.id))!
            return <><p>Source preview · {clock(preview.coverage_start_ms)} to {clock(preview.coverage_end_ms)}</p>
              <ul>{preview.highlights.map(text => <li key={text}>{text}</li>)}</ul></>
          })()}
        </>}
        {recording.report && <>
          {recording.report.basic_mode && <p>Basic report from the recording’s speech.</p>}
          <p>{recording.report.summary}</p>
          {([['Key points', recording.report.key_points], ['Decisions', recording.report.decisions],
             ['Video flow', recording.report.flow]] as const).map(([label, items]) => items.length > 0 && <section key={label}>
            <h3>{label}</h3><ol>{items.map((item, index) => <li key={index}>{item}</li>)}</ol>
          </section>)}
          {recording.report.topics.length > 0 && <section aria-label="Topics"><h3>Topic tree</h3>
            <ul className="topic-tree">{recording.report.topics.map(topic => <li key={topic.name}>
              <strong>{topic.name}</strong> · {topic.definition}
              {topic.subtopics.length > 0 && <ul>{topic.subtopics.map(child => <li key={child.name}>
                <strong>{child.name}</strong> · {child.definition}
              </li>)}</ul>}
            </li>)}</ul>
          </section>}
          {(recording.state === 'done' || recording.state === 'done_partial') && <div className="actions exports" aria-label="Download report">
            {(['pdf', 'docx', 'pptx'] as const).map(kind => (
              <button className="secondary" key={kind} disabled={Boolean(download)} onClick={() => void exportReport(recording, kind)}>
                {download === `${recording.id}/${kind}` ? 'Preparing…' : kind.toUpperCase()}
              </button>
            ))}
          </div>}
        </>}
      </article>)}
    </div>}
  </>
}

type RetentionNotice = Pick<Conversation, 'id' | 'title'> & { expires_at: string }

export function Workspace({ request }: { request: Request }) {
  const redirect = useRef(linkReturn())
  const [history, setHistory] = useState<Conversation[]>([])
  const [notices, setNotices] = useState<RetentionNotice[]>([])
  const [id, setId] = useState(() => redirect.current?.conversation ?? new URLSearchParams(location.search).get('conversation'))
  const [current, setCurrent] = useState<Conversation | null>(null)
  const [mode, setMode] = useState<Mode | null>(() => redirect.current ? modeNames[redirect.current.mode] : null)
  const [open, setOpen] = useState(() => matchMedia('(min-width: 760px)').matches)
  const [title, setTitle] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [more, setMore] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  useEffect(() => {
    const returned = redirect.current
    if (!returned) return
    redirect.current = null
    clearLinkReturn(returned)
    if (!returned.code) {
      setError('Import authorization was declined. Upload the file or captions instead.')
      return
    }
    void request<{ source_id: string; kind: 'captions' | 'recording' }>(`/${returned.conversation}/links/complete`, {
      method: 'POST', body: JSON.stringify({ state: returned.state, code: returned.code }),
    }).then(result => {
      if (result.kind === 'captions' && returned.mode === 'report') {
        return request(`/${returned.conversation}/caption-reports/${result.source_id}/build`, { method: 'POST' })
      }
    }).catch(error => setError(error instanceof Error ? error.message : 'Could not import the authorized source.'))
  }, [request])

  useEffect(() => {
    const controller = new AbortController()
    request<RetentionNotice[]>('/retention-notices', { signal: controller.signal })
      .then(setNotices)
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    request<Conversation[]>('?' + new URLSearchParams({ limit: '26' }), { signal: controller.signal })
      .then(rows => { setHistory(rows.slice(0, 25)); setMore(rows.length > 25) })
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [request])

  useEffect(() => {
    setCurrent(null)
    setConfirmDelete(false)
    if (!id) return
    const controller = new AbortController()
    request<Conversation>(`/${encodeURIComponent(id)}`, { signal: controller.signal })
      .then(setCurrent)
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [id, request])

  function select(next: string | null) {
    const url = new URL(location.href)
    if (next) url.searchParams.set('conversation', next)
    else url.searchParams.delete('conversation')
    window.history.replaceState(null, '', url)
    setError('')
    setId(next)
    if (!matchMedia('(min-width: 760px)').matches) setOpen(false)
  }

  async function action(work: () => Promise<void>) {
    setError('')
    setPending(true)
    try { await work() } catch (error) {
      setError(error instanceof Error ? error.message : 'Something went wrong.')
    } finally { setPending(false) }
  }

  function create(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const name = title.trim()
    if (!name) return
    void action(async () => {
      const created = await request<Conversation>('', { method: 'POST', body: JSON.stringify({ title: name }) })
      setHistory(rows => [created, ...rows])
      setTitle('')
      select(created.id)
    })
  }

  return <div className={open ? 'shell sidebar-open' : 'shell'}>
    {open && <aside className="sidebar" aria-label="Conversation history">
      <div className="sidebar-top"><Brand /><button className="icon-button close" aria-label="Hide history" onClick={() => setOpen(false)}><PanelLeftClose size={19} /></button></div>
      <button className="new" onClick={() => select(null)}><Plus size={18} />New conversation</button>
      <div className="section-label"><History size={15} /> History</div>
      <nav aria-label="Saved conversations">
        {history.map(row => <button className="history-item" key={row.id} aria-current={id === row.id ? 'page' : undefined} onClick={() => select(row.id)}>{row.title}</button>)}
        {!history.length && <p className="empty-history">Saved conversations appear here.</p>}
        {more && <button className="secondary" disabled={pending} onClick={() => void action(async () => {
          const rows = await request<Conversation[]>(`?offset=${history.length}&limit=26`)
          setHistory(previous => [...new Map([...previous, ...rows.slice(0, 25)].map(row => [row.id, row])).values()])
          setMore(rows.length > 25)
        })}>Load more</button>}
      </nav>
    </aside>}
    <main className="main">
      <header className="top">
        <div className="top-left">
          {!open && <button className="icon-button" aria-label="Show conversation history" onClick={() => setOpen(true)}><PanelLeftOpen size={21} /></button>}
          <strong>{current?.title || 'Workspace'}</strong>
        </div>
        <UserButton />
      </header>
      <div className="workspace">
        <Intro />
        <ModePicker mode={mode} onChange={setMode} />
        {error && <p className="error" role="alert">{error}</p>}
        {notices.length > 0 && <section className="composer" aria-label="Retention notices">
          <h2>Conversations expiring soon</h2>
          {notices.map(notice => <article key={notice.id}>
            <p><strong>{notice.title}</strong> expires on {new Date(notice.expires_at).toLocaleDateString()}.</p>
            <div className="actions">
              <button className="secondary" onClick={() => select(notice.id)}>Open conversation</button>
              <button className="secondary" disabled={pending} onClick={() => void action(async () => {
                await request(`/${notice.id}/retention-notice/acknowledge`, { method: 'POST' })
                setNotices(rows => rows.filter(row => row.id !== notice.id))
              })}>Dismiss notice</button>
            </div>
          </article>)}
        </section>}
        {current ? <section className="composer" aria-label="Conversation settings">
          <p>{current.expires_at ? `Saved until ${new Date(current.expires_at).toLocaleDateString()}.` : 'Kept until you delete it.'}</p>
          <div className="actions">
            {current.expires_at && <button className="secondary" disabled={pending} onClick={() => void action(async () => {
              const updated = await request<Conversation>(`/${current.id}/keep`, { method: 'POST' })
              setHistory(rows => rows.map(row => row.id === updated.id ? updated : row))
              setNotices(rows => rows.filter(row => row.id !== updated.id))
              setCurrent(value => value?.id === updated.id ? updated : value)
            })}>Keep conversation</button>}
            {confirmDelete ? <>
              <button className="danger" disabled={pending} onClick={() => void action(async () => {
                await request(`/${current.id}`, { method: 'DELETE' })
                setHistory(rows => rows.filter(row => row.id !== current.id))
                setNotices(rows => rows.filter(row => row.id !== current.id))
                select(null)
              })}>Confirm deletion</button>
              <button className="secondary" onClick={() => setConfirmDelete(false)}>Cancel</button>
            </> : <button className="secondary" onClick={() => setConfirmDelete(true)}>Delete conversation</button>}
          </div>
        </section> : !id && <form className="composer" onSubmit={create}>
          <label htmlFor="title">Conversation name</label>
          <div className="form-row">
            <input id="title" value={title} onChange={event => setTitle(event.target.value)} placeholder="e.g. Product walkthrough" maxLength={120} required />
            <button className="primary" disabled={pending || !title.trim()} type="submit">Create <ArrowRight size={16} /></button>
          </div>
        </form>}
        {current && <SourceReports key={current.id} conversation={current.id} mode={mode} request={request} />}
        <p className="note"><CircleHelp size={15} /> Choose a mode to work with your sources.</p>
      </div>
    </main>
  </div>
}

function AuthenticatedApp() {
  const { isLoaded, isSignedIn, getToken, userId } = useAuth()
  const request = useMemo(() => createRequest(getToken), [getToken])
  const operationsRequest = useMemo(() => createRequest(getToken, 'operations'), [getToken])
  if (!isLoaded) return <main className="welcome"><p role="status">Loading your workspace…</p></main>
  if (isSignedIn && new URLSearchParams(location.search).get('view') === 'operations') {
    return <Operations key={userId} request={operationsRequest} />
  }
  if (isSignedIn) return <Workspace key={userId} request={request} />
  return <main className="welcome"><Brand /><Intro /><SignInButton mode="modal"><button className="primary">Sign in <ArrowRight size={16} /></button></SignInButton></main>
}

const publishableKey = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY?.trim()
createRoot(document.getElementById('root')!).render(publishableKey && apiBase
  ? <ClerkProvider publishableKey={publishableKey}><AuthenticatedApp /></ClerkProvider>
  : <main className="welcome"><Brand /><Intro /><p className="error">The workspace is unavailable. Its sign-in or API configuration is incomplete.</p></main>)
