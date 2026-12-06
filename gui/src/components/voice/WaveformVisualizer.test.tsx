import { afterEach, expect, it, vi } from 'vitest'
import { WaveformVisualizer } from './WaveformVisualizer'

const { effects, refs } = vi.hoisted(() => ({
  effects: [] as Array<() => void | (() => void)>, refs: [] as Array<{ current: unknown }>
}))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useRef<T>(current: T) {
    const ref = { current }
    refs.push(ref)
    return ref
  },
  useEffect(effect: () => void | (() => void)) { effects.push(effect) }
}))

afterEach(() => {
  effects.length = 0
  refs.length = 0
  vi.unstubAllGlobals()
})

it.each(['listening', 'followup_listening', 'speaking'] as const)('animates %s without opening the microphone', (state) => {
  const getUserMedia = vi.fn(async () => { throw new Error('Unexpected microphone request') })
  const draw = vi.fn(() => 17)
  const cancel = vi.fn()
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })
  vi.stubGlobal('requestAnimationFrame', draw)
  vi.stubGlobal('cancelAnimationFrame', cancel)
  WaveformVisualizer({ state })
  refs[0].current = { getContext: () => ({}) }
  const cleanups = effects.map((effect) => effect())
  expect(getUserMedia).not.toHaveBeenCalled()
  expect(draw).toHaveBeenCalledOnce()
  cleanups.forEach((cleanup) => cleanup?.())
  expect(cancel).toHaveBeenCalledExactlyOnceWith(17)
})
