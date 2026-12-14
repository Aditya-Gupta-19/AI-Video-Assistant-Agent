import { workspaceModes, type Request, type WorkspaceMode } from './api'

export type ImportReturn = { state: string; conversation: string; mode: WorkspaceMode; code: string | null }

export function linkReturn(): ImportReturn | null {
  const query = new URLSearchParams(location.search)
  const state = query.get('state')
  if (!state) return null
  const saved = sessionStorage.getItem(`media-import:${state}`)
  if (!saved) return null
  try {
    const { conversation, mode } = JSON.parse(saved)
    if (typeof conversation === 'string' && workspaceModes.includes(mode)) {
      return { state, conversation, mode, code: query.get('code') }
    }
  } catch { /* A stale session entry can be ignored. */ }
  return null
}

export function clearLinkReturn(redirect: ImportReturn) {
  sessionStorage.removeItem(`media-import:${redirect.state}`)
  const url = new URL(location.href)
  for (const name of ['code', 'state', 'error', 'error_description', 'scope', 'authuser', 'prompt']) {
    url.searchParams.delete(name)
  }
  url.searchParams.set('conversation', redirect.conversation)
  window.history.replaceState(null, '', url)
}

export async function importLink(request: Request, conversation: string, url: string, mode: WorkspaceMode) {
  const result = await request<{ authorization_url: string | null; state: string | null }>(
    `/${conversation}/links`, { method: 'POST', body: JSON.stringify({ url, mode }) },
  )
  if (result.authorization_url && result.state) {
    sessionStorage.setItem(`media-import:${result.state}`, JSON.stringify({ conversation, mode }))
    location.assign(result.authorization_url)
  }
}
