import { afterEach, expect, it, vi } from 'vitest'
import { useMicrophoneCapture } from './useMicrophoneCapture'

vi.mock('react', () => ({
  useRef<T>(current: T) { return { current } },
  useCallback<T>(callback: T) { return callback },
  useLayoutEffect: vi.fn()
}))

afterEach(() => vi.unstubAllGlobals())

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: Error) => void } {
  let resolve!: (value: T) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<T>((allow, deny) => { resolve = allow; reject = deny })
  return { promise, resolve, reject }
}

it.each([true, false])('holds the foreground lease until pending microphone access settles (granted: %s)', async (granted) => {
  const acquisition = deferred<MediaStream>()
  const actions: string[] = []
  const end = vi.fn(async () => { actions.push('lease released') })
  const getUserMedia = vi.fn(() => acquisition.promise)
  vi.stubGlobal('window', {
    rex: { beginMicrophoneCapture: async () => ({ ok: true, id: 'capture-lease' }), endMicrophoneCapture: end }
  })
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })
  const begin = useMicrophoneCapture()
  const capture = begin({ audio: true })!
  const rejected = expect(capture.stream).rejects.toBeInstanceOf(Error)
  await vi.waitFor(() => expect(getUserMedia).toHaveBeenCalledOnce())

  capture.close()
  capture.close()
  expect(capture.signal.aborted).toBe(true)
  expect(end).not.toHaveBeenCalled()
  expect(begin({ audio: true })).toBeNull()
  if (granted) {
    acquisition.resolve({
      getTracks: () => [{ stop: () => { actions.push('late track stopped') } }]
    } as unknown as MediaStream)
  } else {
    acquisition.reject(new Error('Permission denied'))
  }
  await rejected
  expect(end).toHaveBeenCalledExactlyOnceWith('capture-lease')
  expect(actions).toEqual(granted ? ['late track stopped', 'lease released'] : ['lease released'])
})
