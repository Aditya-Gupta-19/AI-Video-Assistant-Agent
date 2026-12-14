export type Conversation = {
  id: string
  title: string
  updated_at: string
  expires_at: string | null
}

export type CaptionReport = {
  id: string
  name: string
  end_ms: number
  coverage_start_ms: number
  coverage_end_ms: number
  highlights: string[]
}

export const workspaceModes = ['report', 'chat', 'teach', 'interview'] as const
export type WorkspaceMode = (typeof workspaceModes)[number]

export type Recording = {
  id: string
  name: string
  state: 'queued' | 'running' | 'done' | 'done_partial' | 'failed'
  mode: WorkspaceMode
  stage: string | null
  error_message: string | null
  evidence_state: 'pending' | 'opening' | 'available'
  preview: Pick<CaptionReport, 'coverage_start_ms' | 'coverage_end_ms' | 'highlights'> | null
  report: {
    title: string; summary: string; key_points: string[]; decisions: string[];
    flow: string[]; basic_mode: boolean; topics: TopicBranch[]
  } | null
}

export type SourceSnapshot = {
  local_uploads: boolean
  object_uploads: boolean
  sources: Recording[]
  caption_reports: CaptionReport[]
  event_cursor: number
}
type Topic = { name: string; definition: string }
type TopicBranch = Topic & { subtopics: Topic[] }

export const apiBase = (import.meta.env.VITE_API_URL?.trim() || (import.meta.env.DEV ? 'http://localhost:8000' : ''))
  .replace(/\/$/, '')

type ResponseFormat = 'json' | 'blob' | 'stream'
export type Request = <T>(path: string, init?: RequestInit, format?: ResponseFormat) => Promise<T>

export class ApiError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message)
  }
}

export function createRequest(getToken: () => Promise<string | null>, area: 'conversations' | 'operations' = 'conversations'): Request {
  return async <T>(path: string, init?: RequestInit, format: ResponseFormat = 'json'): Promise<T> => {
    const token = await getToken()
    if (!token) throw new ApiError(401, 'Sign in again to continue.')
    const headers = new Headers(init?.headers)
    headers.set('Authorization', `Bearer ${token}`)
    if (typeof init?.body === 'string') headers.set('Content-Type', 'application/json')
    const response = await fetch(`${apiBase}/v1/${area}${path}`, { ...init, headers })
    if (!response.ok) {
      const body = await response.json().catch(() => null)
      throw new ApiError(response.status, typeof body?.detail === 'string' ? body.detail : 'This request failed. Try again.')
    }
    if (response.status === 204) return undefined as T
    if (format === 'stream') {
      if (!response.body || !response.headers.get('content-type')?.startsWith('text/event-stream')) {
        throw new Error('Live updates are unavailable.')
      }
      return response.body as T
    }
    return format === 'blob' ? await response.blob() as T : response.json()
  }
}
