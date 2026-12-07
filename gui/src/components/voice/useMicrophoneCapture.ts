import { useCallback, useLayoutEffect, useRef } from 'react'

interface MicrophoneCapture {
  stream: Promise<MediaStream>
  signal: AbortSignal
  close: () => void
}

export function useMicrophoneCapture(): (constraints: MediaStreamConstraints) => MicrophoneCapture | null {
  const current = useRef<MicrophoneCapture | null>(null)
  useLayoutEffect(() => () => current.current?.close(), [])

  return useCallback((constraints) => {
    if (current.current) return null
    const controller = new AbortController()
    let id: string | undefined
    let media: MediaStream | undefined
    let acquiring = true
    const retire = (): void => {
      media?.getTracks().forEach((track) => track.stop())
      if (id) void window.rex.endMicrophoneCapture(id).catch(() => {})
      id = undefined
      if (current.current === capture) current.current = null
    }
    const capture: MicrophoneCapture = {
      signal: controller.signal,
      close() {
        if (controller.signal.aborted) return
        controller.abort()
        if (!acquiring) retire()
      },
      stream: Promise.resolve().then(async () => {
        try {
          controller.signal.throwIfAborted()
          const permission = await window.rex.beginMicrophoneCapture()
          id = permission.id
          controller.signal.throwIfAborted()
          if (!permission.ok) throw new Error('Microphone capture is unavailable. Try again.')
          media = await navigator.mediaDevices.getUserMedia(constraints)
          controller.signal.throwIfAborted()
          return media
        } finally {
          // The permission request can still return a live track after close().
          acquiring = false
          if (!media || controller.signal.aborted) retire()
        }
      })
    }
    current.current = capture
    return capture
  }, [])
}
