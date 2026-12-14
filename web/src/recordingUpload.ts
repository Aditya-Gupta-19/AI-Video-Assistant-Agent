import { ApiError, type Request, type WorkspaceMode } from './api'

type Upload = {
  id: string
  part_bytes: number
  source_id: string | null
  completed: boolean
  ready_to_complete: boolean
  parts: Record<string, string>
}

async function checksum(part: Blob) {
  const hash = await crypto.subtle.digest('SHA-256', await part.arrayBuffer())
  return btoa(String.fromCharCode(...new Uint8Array(hash)))
}

export async function uploadMultipart(
  request: Request, conversation: string, file: File, mode: WorkspaceMode,
  progress: (percent: number) => void,
) {
  const key = `recording:${conversation}:${mode}:${file.name}:${file.size}:${file.lastModified}`
  let clientId = sessionStorage.getItem(key) || crypto.randomUUID()
  sessionStorage.setItem(key, clientId)
  const root = `/${conversation}/uploads`
  const begin = () => request<Upload>(root, {
    method: 'POST',
    body: JSON.stringify({ client_id: clientId, name: file.name.slice(-120), size: file.size, mode }),
  })
  let upload
  try {
    upload = await begin()
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 410) throw error
    clientId = crypto.randomUUID()
    sessionStorage.setItem(key, clientId)
    upload = await begin()
  }
  if (upload.completed && upload.source_id) {
    sessionStorage.removeItem(key)
    return upload.source_id
  }
  const path = `${root}/${upload.id}`
  for (let offset = 0, number = 1; !upload.ready_to_complete && offset < file.size; offset += upload.part_bytes, number++) {
    const part = file.slice(offset, offset + upload.part_bytes)
    const digest = await checksum(part)
    if (upload.parts[number] !== digest) {
      const grant = await request<{ url: string; headers: Record<string, string> }>(
        `${path}/parts/${number}`, { method: 'POST', body: JSON.stringify({ checksum: digest }) },
      )
      const response = await fetch(grant.url, { method: 'PUT', body: part, headers: grant.headers, credentials: 'omit' })
      if (!response.ok) throw new Error('An upload part failed. Retry the same file to resume.')
    }
    progress(Math.min(100, Math.floor((offset + part.size) * 100 / file.size)))
  }
  const result = await request<{ source_id: string }>(`${path}/complete`, { method: 'POST' })
  sessionStorage.removeItem(key)
  return result.source_id
}
