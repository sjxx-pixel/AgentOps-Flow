export interface Frame { id: string | undefined; event: string; data: string }

export async function* readFrames(body: ReadableStream<Uint8Array>): AsyncGenerator<Frame> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let pending = ''
  let id: string | undefined
  let event = 'message'
  let data: string[] = []
  try {
    while (true) {
      const chunk = await reader.read()
      pending += chunk.done ? decoder.decode() : decoder.decode(chunk.value, { stream: true })
      while (true) {
        const lineEnd = pending.search(/[\r\n]/)
        if (lineEnd < 0 || (!chunk.done && pending[lineEnd] === '\r' && lineEnd === pending.length - 1)) break
        const line = pending.slice(0, lineEnd)
        pending = pending.slice(lineEnd + (pending.slice(lineEnd, lineEnd + 2) === '\r\n' ? 2 : 1))
        if (!line) {
          if (data.length) yield { id, event, data: data.join('\n') }
          id = undefined
          event = 'message'
          data = []
          continue
        }
        const separator = line.indexOf(':')
        const field = separator < 0 ? line : line.slice(0, separator)
        const value = separator < 0 ? '' : line.slice(separator + 1).replace(/^ /, '')
        if (field === 'id' && !value.includes('\0')) id = value
        if (field === 'event') event = value
        if (field === 'data') data.push(value)
      }
      if (chunk.done) break
    }
  } finally {
    try { await reader.cancel() } catch { /* A failed connection has already closed. */ }
    reader.releaseLock()
  }
}

export function consumeFrame(cursor: number, frame: Frame, handle: (frame: Frame, data: unknown) => void) {
  if (frame.event === 'heartbeat') {
    handle(frame, JSON.parse(frame.data))
    return cursor
  }
  if (!frame.id || !/^\d+$/.test(frame.id)) return cursor
  const next = Number(frame.id)
  if (!Number.isSafeInteger(next) || next <= cursor) return cursor
  handle(frame, JSON.parse(frame.data))
  return next
}
