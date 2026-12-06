import { useLayoutEffect, useState } from 'react'
import type { AgentConsentStatus } from '../../types/ipc'

export function useFocusedPermissionStatus<Result>(read: (requestId: string) => Promise<Result>,
  busy: boolean, reload: number,
  expiresAt?: (result: Result | { status: 'unavailable' }) => string | undefined): Result | { status: 'unavailable' } | null {
  const [state, setState] = useState<Result | { status: 'unavailable' } | null>(null)
  useLayoutEffect(() => {
    let request: string | null = null
    let expiryTimer: ReturnType<typeof setTimeout> | undefined
    function retire(): void {
      if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
      request = null
      clearTimeout(expiryTimer)
    }
    function clear(): void {
      retire()
      setState(null)
    }
    function load(): void {
      clear()
      if (busy || document.hidden || !document.hasFocus()) return
      const id = crypto.randomUUID()
      request = id
      function publish(value: Result | { status: 'unavailable' }): void {
        if (request !== id) return
        request = null
        if (document.hidden || !document.hasFocus()) return
        const expiry = expiresAt?.(value)
        if (expiry) {
          const remaining = Date.parse(expiry) - Date.now()
          if (remaining > 0) expiryTimer = setTimeout(load, Math.min(remaining, 2_147_483_647))
        }
        setState(value)
      }
      void read(id).then(publish, () => publish({ status: 'unavailable' }))
    }
    load()
    window.addEventListener('focus', load)
    window.addEventListener('blur', clear)
    document.addEventListener('visibilitychange', load)
    return () => {
      retire()
      window.removeEventListener('focus', load)
      window.removeEventListener('blur', clear)
      document.removeEventListener('visibilitychange', load)
    }
  }, [busy, expiresAt, read, reload])
  return state
}

function agentConsentExpiry(state: AgentConsentStatus): string | undefined {
  return state.status === 'ready' ? state.approval?.expiresAt : undefined
}

export function useAgentConsentStatus(read: (requestId: string) => Promise<AgentConsentStatus>,
  busy: boolean, reload: number): AgentConsentStatus | null {
  const state = useFocusedPermissionStatus<AgentConsentStatus>(read, busy, reload, agentConsentExpiry)
  const expiresAt = state && agentConsentExpiry(state)
  return expiresAt && Date.parse(expiresAt) <= Date.now() ? { status: 'ready', approval: null } : state
}
