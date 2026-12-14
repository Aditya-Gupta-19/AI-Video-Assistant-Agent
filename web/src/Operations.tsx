import { useEffect, useState } from 'react'
import { ApiError, type Request } from './api'

type Overview = {
  measured_at: string
  customers_with_saved_conversations: number
  saved_conversations: number
  saved_chat_turns: number
  saved_lessons: number
  saved_interviews: number
  oldest_queued_seconds: number | null
  recordings_by_mode_and_state: { mode: string; state: string; recordings: number }[]
}

export function Operations({ request }: { request: Request }) {
  const [data, setData] = useState<Overview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const workspace = new URL(location.href)
  workspace.searchParams.delete('view')

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError('')
    void request<Overview>('/overview', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result) })
      .catch(error => {
        if (controller.signal.aborted) return
        setData(null)
        setError(error instanceof ApiError && error.status === 404
          ? 'Operations access is unavailable for this account.'
          : 'Could not load operations data. Try refreshing.')
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [request, revision])

  return <main className="workspace operations">
    <a href={workspace.toString()}>Back to workspace</a>
    <h1>Workspace operations</h1>
    {error && <p className="error" role="alert">{error}</p>}
    {loading && <p role="status">Loading activity…</p>}
    {!loading && <button className="secondary" onClick={() => setRevision(value => value + 1)}>Refresh activity</button>}
    {data && <div className="previews">
      <section className="composer" aria-label="Saved activity">
        <h2>Saved activity</h2>
        <p>As of {new Date(data.measured_at).toLocaleString()}</p>
        <dl className="ops-counts">
          <div><dt>Customers with saved conversations</dt><dd>{data.customers_with_saved_conversations}</dd></div>
          <div><dt>Conversations</dt><dd>{data.saved_conversations}</dd></div>
          <div><dt>Chat turns</dt><dd>{data.saved_chat_turns}</dd></div>
          <div><dt>Lessons</dt><dd>{data.saved_lessons}</dd></div>
          <div><dt>Interviews</dt><dd>{data.saved_interviews}</dd></div>
        </dl>
      </section>
      <section className="composer" aria-label="Recording workload">
        <h2>Recording workload</h2>
        <p>{data.oldest_queued_seconds === null
          ? 'No recordings are waiting.'
          : `Oldest queued recording · ${data.oldest_queued_seconds.toLocaleString()} seconds`}</p>
        {data.recordings_by_mode_and_state.length > 0 && <table className="ops-table">
          <thead><tr><th scope="col">Mode</th><th scope="col">State</th><th scope="col">Recordings</th></tr></thead>
          <tbody>{data.recordings_by_mode_and_state.map(row => <tr key={`${row.mode}/${row.state}`}>
            <td>{row.mode}</td><td>{row.state.replaceAll('_', ' ')}</td><td>{row.recordings}</td>
          </tr>)}</tbody>
        </table>}
      </section>
    </div>}
  </main>
}
