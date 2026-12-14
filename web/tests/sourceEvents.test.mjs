import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { createServer } from 'vite'

let server
let watchSources

before(async () => {
  server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom' })
  watchSources = (await server.ssrLoadModule('/src/sourceEvents.ts')).watchSources
})
after(async () => { await server?.close() })

const snapshot = event_cursor => ({ event_cursor, local_uploads: false, sources: [], caption_reports: [] })
const encoded = (...parts) => new ReadableStream({
  start(controller) {
    for (const part of parts) controller.enqueue(new TextEncoder().encode(part))
    controller.close()
  },
})

test('loads snapshot first, reassembles split frames and skips replay already covered', { timeout: 5000 }, async () => {
  const abort = new AbortController()
  const seen = []
  let snapshots = 0
  const consume = async (path, options, format) => {
    seen.push(path)
    assert.equal(options.signal, abort.signal)
    if (path.endsWith('/recordings')) return snapshot([0, 1, 8][snapshots++])
    assert.equal(format, 'stream')
    assert.equal(options.headers.Accept, 'text/event-stream')
    assert.equal(path, '/workspace/events?after=0')
    return encoded(
      ': connected\r\n\r\nid: 1\r\nevent: chan',
      'ged\r\ndata: {}\r\n\r\n',
      'id: 1\nevent: changed\ndata: {}\n\n',
      'event: reset\ndata: {}\n\n',
    )
  }
  const cursors = []
  await watchSources(consume, '/workspace', abort.signal, state => {
    cursors.push(state.event_cursor)
    if (state.event_cursor === 8) abort.abort()
  }, assert.fail)
  assert.deepEqual(seen, [
    '/workspace/recordings', '/workspace/events?after=0', '/workspace/recordings', '/workspace/recordings',
  ])
  assert.deepEqual(cursors, [0, 1, 8])
})

test('polls a new snapshot when the stream is busy', { timeout: 6000 }, async () => {
  const abort = new AbortController()
  const seen = []
  const cursors = []
  await watchSources(async path => {
    seen.push(path)
    return path.endsWith('/recordings')
      ? snapshot(cursors.length === 0 ? 3 : 4)
      : encoded('event: busy\ndata: {}\n\n')
  }, '/workspace', abort.signal, state => {
    cursors.push(state.event_cursor)
    if (state.event_cursor === 4) abort.abort()
  }, assert.fail)
  assert.deepEqual(seen, ['/workspace/recordings', '/workspace/events?after=3', '/workspace/recordings'])
  assert.deepEqual(cursors, [3, 4])
})
