import { useEffect, useState } from 'react'
import { ApiError, type Request } from './api'

type Mode = 'teach' | 'interview'
type Source = { id: string; name: string; ready: boolean; opening?: boolean }
type Span = { id: string; name: string; start_ms: number; end_ms: number; preview_only?: boolean }
type Review = {
  position: number; answer: string; result: 'matched' | 'review' | 'skipped' | 'reflected'
  expected_term: string; prompt: string; evidence: Span & { text: string }; practice?: string
  semantic_review?: { verdict: 'supported' | 'partial' | 'unsupported' | 'unclear'; quote: string }
}
type Session = {
  id: string; goal: string; coverage: Span[]; position: number; total: number; request_count: number
  current: { prompt: string; kind?: 'explain'; topic?: string } | null; topics: string[]; responses: Review[]
  semantic_reviews: boolean
  complete: boolean; expired: boolean; opened_at: string; deadline_at: string | null; server_time: string
}

const reviewLabel = {
  supported: 'Your answer is supported by the recording.',
  partial: 'The recording supports part of your answer.',
  unsupported: 'The recording does not support this answer.',
  unclear: 'The local review could not verify this answer.',
}

function clock(ms: number) {
  const seconds = Math.max(0, Math.floor(ms / 1000))
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

export function SourceLearning({ conversation, request, sources, mode }: {
  conversation: string; request: Request; sources: Source[]; mode: Mode
}) {
  const [selected, setSelected] = useState<string[]>([])
  const [session, setSession] = useState<Session | null>(null)
  const [ready, setReady] = useState(false)
  const [editing, setEditing] = useState(false)
  const [goal, setGoal] = useState('')
  const [count, setCount] = useState(10)
  const [answer, setAnswer] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [timer, setTimer] = useState({ elapsed: 0, left: 0 })
  const [review, setReview] = useState(false)
  const [practicePosition, setPracticePosition] = useState<number | null>(null)
  const [recall, setRecall] = useState('')
  const path = `/${conversation}/learning/${mode}`
  const interview = mode === 'interview'
  const sourceIds = selected.filter(id => sources.some(source => source.ready && source.id === id))

  useEffect(() => {
    const controller = new AbortController()
    void request<Session | null>(path, { signal: controller.signal })
      .then(value => { setSession(value); setReady(true) })
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [request, path])

  useEffect(() => {
    if (!session?.deadline_at || session.complete) return
    const end = Date.parse(session.deadline_at)
    const opened = Date.parse(session.opened_at)
    const serverTime = Date.parse(session.server_time)
    const attached = performance.now()
    function update() {
      const now = serverTime + performance.now() - attached
      setTimer({ left: end - now, elapsed: now - opened })
    }
    update()
    const timer = setInterval(update, 500)
    return () => clearInterval(timer)
  }, [session])

  const locallyExpired = Boolean(interview && session?.current && timer.elapsed > 0 && timer.left <= 0)

  async function save(body: unknown, suffix = '') {
    setPending(true)
    setError('')
    try {
      const value = await request<Session>(path + suffix, { method: 'POST', body: JSON.stringify(body) })
      setSession(value)
      setEditing(false)
      setAnswer('')
      if (!suffix || suffix.endsWith('/answer')) setReview(!interview && Boolean(suffix))
      if (suffix.includes('/practice/')) {
        setPracticePosition(null)
        setRecall('')
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 409 && suffix) {
        try {
          setSession(await request<Session | null>(path))
          setAnswer('')
        } catch { /* The original response remains visible. */ }
      }
      setError(error instanceof Error ? error.message : 'Could not save your progress.')
    } finally {
      setPending(false)
    }
  }

  const latest = session?.responses[session.responses.length - 1]
  const practicing = practicePosition === null ? undefined : session?.responses[practicePosition]
  return <section className="composer learning" aria-label={interview ? 'Interview' : 'Teach'}>
    <h2>{interview ? 'Practice interview' : 'Learn from your sources'}</h2>
    {error && <p className="error" role="alert">{error}</p>}
    {!ready && !error && <p role="status">Loading saved progress…</p>}
    {ready && (!session || editing) && <form onSubmit={event => {
      event.preventDefault()
      void save({ session_id: crypto.randomUUID(), replace_id: session?.id, source_ids: sourceIds, goal, count })
    }}>
      <fieldset disabled={pending}>
        <legend>Choose up to six sources</legend>
        {sources.length === 0 && <p>Add a recording or captions to get started.</p>}
        {sources.map(source => <label className="scope-item" key={source.id}>
          <input type="checkbox" checked={sourceIds.includes(source.id)}
            disabled={!source.ready || (!sourceIds.includes(source.id) && sourceIds.length === 6)}
            onChange={event => setSelected(event.target.checked
              ? [...sourceIds, source.id] : sourceIds.filter(id => id !== source.id))} />
          {source.name}{source.opening ? ' · Opening excerpt available' : source.ready ? '' : ' · Processing'}
        </label>)}
        {interview ? <label>Questions <input type="number" min={1} max={30} required value={count}
          onChange={event => setCount(event.target.valueAsNumber)} /></label> :
          <label>What do you want to understand? <input maxLength={500} value={goal}
            onChange={event => setGoal(event.target.value)} /></label>}
      </fieldset>
      {sources.some(source => source.opening && sourceIds.includes(source.id)) &&
        <p>This session will use the opening excerpts available now. Wait for the full recording to include later material.</p>}
      {session && <p>Starting again replaces your saved {interview ? 'interview' : 'lesson'} in this conversation.</p>}
      <div className="actions">
        <button className="primary" disabled={pending || !sourceIds.length}>{interview ? 'Start interview' : 'Start lesson'}</button>
        {session && <button type="button" className="secondary" onClick={() => setEditing(false)}>Cancel</button>}
      </div>
    </form>}
    {session && !editing && <>
      <p>Available evidence</p>
      <ul>{session.coverage.map(source => <li key={source.id}>
        {source.name} · {clock(source.start_ms)}–{clock(source.end_ms)}{source.preview_only && ' · Opening excerpt'}
      </li>)}</ul>
      {interview && session.total < session.request_count &&
        <p>The selected evidence supports {session.total} of the {session.request_count} requested questions.</p>}
      {!interview && <details><summary>Lesson plan ({session.total} steps)</summary>
        {session.goal && <p>Goal · {session.goal}</p>}
        <ol>{session.topics.map((topic, index) => <li key={index}>{topic}</li>)}</ol>
      </details>}
      {session.current && !locallyExpired && !review && !practicing && <form onSubmit={event => {
        event.preventDefault()
        void save({ position: session.position, answer: answer.trim() }, `/${session.id}/answer`)
      }}>
        <h3>{interview ? 'Question' : 'Step'} {session.position + 1} of {session.total}</h3>
        {interview ? <>
          <p>Interview time left <time>{clock(timer.left)}</time></p>
          {timer.elapsed >= 180000 && <p role="status">Three minutes have passed on this question. You can keep answering.</p>}
          {!session.current.kind && <p>What term completes the statement from your source?</p>}
          <p>{session.current.prompt}</p>
        </> : <p>What do you already understand about <strong>{session.current.topic}</strong>? Explain your reasoning or describe what is unclear.</p>}
        <label>Your {interview ? 'answer' : 'reasoning'}
          <textarea rows={3} maxLength={4000} value={answer} disabled={pending}
            onChange={event => setAnswer(event.target.value)} />
        </label>
        <button className="primary" disabled={pending}>{interview ? (answer.trim() ? 'Submit answer' : 'Skip question') : 'Reveal explanation'}</button>
      </form>}
      {review && latest && !interview && !practicing && <div>
        <h3>{latest.expected_term}</h3>
        <blockquote>{latest.evidence.text}</blockquote>
        <p>{latest.evidence.name} · {clock(latest.evidence.start_ms)}–{clock(latest.evidence.end_ms)}</p>
        <div className="actions">
          <button className="secondary" onClick={() => setPracticePosition(latest.position)}>Practice from memory</button>
          {session.current && <button className="secondary" onClick={() => setReview(false)}>Continue lesson</button>}
        </div>
      </div>}
      {practicing && <form onSubmit={event => {
        event.preventDefault()
        if (recall.trim()) void save({ answer: recall.trim() }, `/${session.id}/practice/${practicing.position}`)
      }}>
        <h3>Practice from memory</h3>
        <p>Explain what the recording said about {practicing.expected_term} in your own words.</p>
        <label>Practice response
          <textarea rows={3} maxLength={4000} required value={recall} disabled={pending}
            onChange={event => setRecall(event.target.value)} />
        </label>
        <div className="actions">
          <button className="primary" disabled={pending || !recall.trim()}>Save practice</button>
          <button type="button" className="secondary" disabled={pending}
            onClick={() => { setPracticePosition(null); setRecall('') }}>Cancel</button>
        </div>
      </form>}
      {(session.complete || locallyExpired) && <p role="status">{session.expired || locallyExpired
        ? 'The 30-minute interview has ended.' : interview ? 'Interview complete.' : 'Lesson complete.'}</p>}
      {session.responses.length > 0 && !practicing && <details open={interview && (session.complete || locallyExpired)}>
        <summary>{interview ? 'Answer review' : 'Completed steps'} ({session.responses.length})</summary>
        {interview && <p>Compare your answer with the quoted passage. Local semantic review, when available, checks paraphrases after the interview ends.</p>}
        <ol>{session.responses.map(item => <li key={item.position}>
          <strong>{item.expected_term}</strong> {item.result === 'matched' ? '· Source term matched' :
            item.result === 'review' ? '· Compare your answer with the source' : item.result === 'skipped' ? '· Skipped' : ''}
          {item.answer && <p>Your response · {item.answer}</p>}
          {item.practice && <p>Practice response · {item.practice}</p>}
          <blockquote>{item.evidence.text}</blockquote>
          <p>{item.evidence.name} · {clock(item.evidence.start_ms)}–{clock(item.evidence.end_ms)}</p>
          {item.semantic_review && <p>{reviewLabel[item.semantic_review.verdict]} {item.semantic_review.quote &&
            <q>{item.semantic_review.quote}</q>}</p>}
          <div className="actions">
            {!interview && <button className="secondary" onClick={() => setPracticePosition(item.position)}>Practice from memory</button>}
            {session.semantic_reviews && !item.semantic_review && Boolean(item.practice || item.answer) &&
              (!interview || session.complete || locallyExpired) &&
              <button className="secondary" disabled={pending}
                onClick={() => void save(null, `/${session.id}/review/${item.position}`)}>Request local review</button>}
          </div>
        </li>)}</ol>
      </details>}
      {!practicing && (session.complete || locallyExpired) && <button className="secondary" onClick={() => setEditing(true)}>
        {interview ? 'Set up a new interview' : 'Set up a new lesson'}
      </button>}
    </>}
  </section>
}
