import { describe, expect, it } from 'vitest'
import { consumeFrame, readFrames } from '../sse'

const encoder = new TextEncoder()
function stream(text: string, chunkSize: number) {
  const bytes = encoder.encode(text)
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (let index = 0; index < bytes.length; index += chunkSize) {
        controller.enqueue(bytes.slice(index, index + chunkSize))
      }
      controller.close()
    },
  })
}

describe('authenticated log stream framing', () => {
  it('reassembles split UTF-8, accepts CRLF, and ignores an incomplete final frame', async () => {
    const events = []
    for await (const frame of readFrames(stream(
      ': keep-alive\r\n\r\nid: 1\r\nevent: log_chunk\r\ndata: {"text":"测试 ✅"}\r\n\r\n' +
      'event: stage_update\ndata: {"status":\ndata: "RUNNING"}\n\n' +
      'id: 3\nevent: log_chunk\ndata: {"text":"partial"}', 1,
    ))) events.push(frame)
    expect(events).toEqual([
      { id: '1', event: 'log_chunk', data: '{"text":"测试 ✅"}' },
      { id: undefined, event: 'stage_update', data: '{"status":\n"RUNNING"}' },
    ])
  })

  it('resumes at the last processed id and discards duplicate persisted records', async () => {
    const handled: unknown[] = []
    const apply = (frame: { event: string }, data: unknown) => handled.push([frame.event, data])
    let cursor = 0
    const first = 'id: 1\nevent: stage_update\ndata: {"status":"RUNNING"}\n\n' +
      'id: 2\nevent: log_chunk\ndata: {"text":"一次"}\n\n' +
      'id: 3\nevent: log_chunk\ndata: {"text":"disconnected'
    for await (const frame of readFrames(stream(first, 4))) cursor = consumeFrame(cursor, frame, apply)
    expect(cursor).toBe(2)
    const resumed = 'id: 2\nevent: log_chunk\ndata: {"text":"一次"}\n\n' +
      'event: heartbeat\ndata: {"offset":99}\n\n' +
      'id: 3\nevent: log_chunk\ndata: {"text":"二次"}\n\n' +
      'id: 4\nevent: done\ndata: {"status":"SUCCEEDED"}\n\n'
    for await (const frame of readFrames(stream(resumed, 3))) cursor = consumeFrame(cursor, frame, apply)
    expect(cursor).toBe(4)
    expect(handled).toEqual([
      ['stage_update', { status: 'RUNNING' }], ['log_chunk', { text: '一次' }],
      ['heartbeat', { offset: 99 }], ['log_chunk', { text: '二次' }], ['done', { status: 'SUCCEEDED' }],
    ])
  })
})