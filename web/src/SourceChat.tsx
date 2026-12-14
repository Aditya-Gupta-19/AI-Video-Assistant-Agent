import { useEffect, useRef, useState } from 'react'
import type { Request } from './api'

type Source = { id: string; name: string; ready: boolean; opening?: boolean }
type Citation = { source_id: string; source_name: string; start_ms: number; end_ms: number; quote: string }
type Turn = {
  id: string; question: string; answer: string; citations: Citation[]
  coverage: { id: string; name: string; start_ms: number; end_ms: number; preview_only: boolean }[]
}

function clock(ms: number) {
  const seconds = Math.floor(ms / 1000)
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

export function SourceChat({ conversation, sources, request }: {
  conversation: string; sources: Source[]; request: Request
}) {
  const [selected, setSelected] = useState<string[]>([])
  const [turns, setTurns] = useState<Turn[]>([])
  const [question, setQuestion] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const requestKey = useRef<{ content: string; id: string } | null>(null)
  const path = `/${conversation}/chat`
  const scope = selected.filter(id => sources.some(source => source.id === id && source.ready))

  useEffect(() => {
    const controller = new AbortController()
    request<Turn[]>(path, { signal: controller.signal }).then(rows => {
      if (!controller.signal.aborted) setTurns(prior => [...new Map([...rows, ...prior].map(row => [row.id, row])).values()])
    }).catch(error => {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : 'Could not load chat history.')
    })
    return () => controller.abort()
  }, [path, request])

  async function ask(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = question.trim()
    if (!scope.length || text.length < 3 || busy) return
    const content = JSON.stringify([text, [...scope].sort()])
    if (requestKey.current?.content !== content) requestKey.current = { content, id: crypto.randomUUID() }
    setBusy(true)
    setError('')
    try {
      const turn = await request<Turn>(path, {
        method: 'POST', body: JSON.stringify({ question: text, source_ids: scope, client_id: requestKey.current.id }),
      })
      setTurns(rows => rows.some(row => row.id === turn.id) ? rows : [...rows, turn])
      setQuestion('')
      requestKey.current = null
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Could not send the question.')
    } finally {
      setBusy(false)
    }
  }

  return <section className="previews" aria-label="Chat with sources">
    <form className="composer" onSubmit={ask}>
      <fieldset>
        <legend>Sources for this question</legend>
        {!sources.length && <p>Add a recording or timed captions above.</p>}
        {sources.map(source => <label className="scope-item" key={source.id}>
          <input type="checkbox" disabled={!source.ready || busy || (!scope.includes(source.id) && scope.length === 6)}
            checked={scope.includes(source.id)}
            onChange={event => setSelected(ids => event.target.checked ? [...ids, source.id] : ids.filter(id => id !== source.id))} />
          {source.name}{source.opening ? ' · Opening excerpt available' : !source.ready && ' · Processing'}
        </label>)}
      </fieldset>
      <label htmlFor="chat-question">Question</label>
      <div className="form-row">
        <input id="chat-question" maxLength={500} value={question} onChange={event => setQuestion(event.target.value)} disabled={busy} />
        <button className="primary" disabled={!scope.length || question.trim().length < 3 || busy}>
          {busy ? 'Looking for evidence…' : 'Ask'}
        </button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
    </form>
    <div className="previews" aria-live="polite">
      {turns.map(turn => <article className="composer" key={turn.id}>
        <h2>{turn.question}</h2>
        <p>{turn.answer}</p>
        {turn.coverage?.filter(span => span.preview_only).map(span =>
          <p key={span.id}>Opening excerpt · {span.name} · {clock(span.start_ms)}–{clock(span.end_ms)}</p>)}
        {turn.citations.length > 0 && <ul>{turn.citations.map(cite => (
          <li key={`${cite.source_id}:${cite.start_ms}:${cite.quote}`}>
            <strong>{cite.source_name} · {clock(cite.start_ms)}–{clock(cite.end_ms)}</strong>
            <div>{cite.quote}</div>
          </li>
        ))}</ul>}
      </article>)}
    </div>
  </section>
}
