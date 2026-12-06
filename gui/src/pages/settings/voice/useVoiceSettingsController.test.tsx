import { afterEach, expect, it, vi } from 'vitest'
import { useVoiceSettingsController } from './useVoiceSettingsController'

const { cleanup } = vi.hoisted(() => ({ cleanup: { capture: undefined as (() => void) | undefined } }))

vi.mock('react', () => ({
  useState<T>(initial: T) { return [initial, vi.fn()] },
  useRef<T>(current: T) { return { current } },
  useCallback<T>(callback: T) { return callback },
  useEffect: vi.fn(),
  useLayoutEffect(setup: () => () => void) { cleanup.capture = setup() }
}))
vi.mock('../../../components/ui/Toast', () => ({ useToast: () => vi.fn() }))
vi.mock('./voiceHelpers', async (original) => ({
  ...await original<typeof import('./voiceHelpers')>(),
  runEnrollmentCountdown: async () => {},
  captureEnrollmentSample: async () => [0.1],
  sleep: async () => {}
}))

afterEach(() => {
  cleanup.capture = undefined
  vi.unstubAllGlobals()
})

it('observes Settings enrollment before microphone permission and retires a late stream on exit', async () => {
  let grant!: (stream: MediaStream) => void
  const pending = new Promise<MediaStream>((resolve) => { grant = resolve })
  const actions: string[] = []
  const begin = vi.fn(async () => {
    actions.push('lease acquired')
    return { ok: true, id: 'settings-lease' }
  })
  const end = vi.fn(async () => { actions.push('lease released') })
  const enroll = vi.fn(async () => ({ ok: true }))
  const getUserMedia = vi.fn(() => {
    actions.push('permission requested')
    return pending
  })
  vi.stubGlobal('window', {
    rex: { beginMicrophoneCapture: begin, endMicrophoneCapture: end, enrollVoice: enroll }
  })
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })

  const settings = useVoiceSettingsController()
  const enrollment = settings.handleStartEnrollment()
  await vi.waitFor(() => expect(getUserMedia).toHaveBeenCalledOnce())
  const duplicate = settings.handleStartEnrollment()
  try {
    expect(actions).toEqual(['lease acquired', 'permission requested'])
    cleanup.capture?.()
    expect(end).not.toHaveBeenCalled()
  } finally {
    grant({
      getTracks: () => [{ stop: () => { actions.push('track stopped') } }]
    } as unknown as MediaStream)
    await Promise.all([enrollment, duplicate])
  }
  expect(getUserMedia).toHaveBeenCalledOnce()
  expect(actions).toEqual(['lease acquired', 'permission requested', 'track stopped', 'lease released'])
  expect(end).toHaveBeenCalledExactlyOnceWith('settings-lease')
  expect(enroll).not.toHaveBeenCalled()
})
