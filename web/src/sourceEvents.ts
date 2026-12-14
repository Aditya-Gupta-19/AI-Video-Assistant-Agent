import { ApiError, type Request, type SourceSnapshot } from './api'

const retryMs = 2500

function wait(signal: AbortSignal, ms: number) {
  return new Promise<void>(resolve => {
    if (signal.aborted) return resolve()
    const finish = () => {
      clearTimeout(timer)
      signal.removeEventListener('abort', finish)
      resolve()
    }
    const timer = setTimeout(finish, ms)
    signal.addEventListener('abort', finish, { once: true })
  })
}

async function receive(
  stream: ReadableStream<Uint8Array>, changed: (cursor: number | null) => Promise<void>,
) {
  const reader = stream.getReader()
  const decoder = new TextDecoder()
  let pending = ''
  try {
    while (true) {
      const chunk = await reader.read()
      if (chunk.done) return
      const events = (pending + decoder.decode(chunk.value, { stream: true })).split(/\r?\n\r?\n/)
      pending = events.pop() ?? ''
      if (pending.length > 8192) throw new Error('The live update was too large.')
      let latest: number | undefined
      for (const event of events) {
        const lines = event.split(/\r?\n/)
        const kind = lines.find(line => line.startsWith('event:'))?.slice(6).trim()
        if (kind === 'reset') { await changed(null); return }
        if (kind === 'unavailable') throw new ApiError(404, 'Conversation not found.')
        if (kind === 'busy') throw new Error('Live updates are busy.')
        if (kind === 'changed') {
          const field = lines.find(line => line.startsWith('id:'))
          const sequence = field ? Number(field.slice(3).trim()) : NaN
          if (Number.isSafeInteger(sequence) && sequence > 0) latest = Math.max(latest ?? 0, sequence)
        }
      }
      if (latest !== undefined) await changed(latest)
    }
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}

export async function watchSources(
  request: Request, path: string, signal: AbortSignal,
  onSnapshot: (snapshot: SourceSnapshot) => void, onError: (error: Error) => void,
) {
  let cursor: number | undefined
  async function refresh() {
    const snapshot = await request<SourceSnapshot>(`${path}/recordings`, { signal })
    if (!signal.aborted) {
      cursor = snapshot.event_cursor
      onSnapshot(snapshot)
    }
  }
  while (!signal.aborted) {
    let began = 0
    try {
      if (cursor === undefined) await refresh()
      if (signal.aborted) return
      began = Date.now()
      const stream = await request<ReadableStream<Uint8Array>>(
        `${path}/events?after=${cursor}`, { signal, headers: { Accept: 'text/event-stream' } }, 'stream',
      )
      await receive(stream, async sequence => {
        if (sequence === null || cursor === undefined || sequence > cursor) await refresh()
      })
      // Clean renewal is expected. Back off on proxies that immediately close idle streams.
      if (Date.now() - began < 1000) {
        cursor = undefined
        await wait(signal, retryMs)
      }
    } catch (error) {
      if (signal.aborted) return
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        onError(error)
        return
      }
      // Snapshot reads also provide the polling fallback during an SSE outage.
      cursor = undefined
      if (!began && error instanceof Error) onError(error)
      await wait(signal, retryMs)
    }
  }
}
