import { execFile } from 'child_process'
import type { ModelDiscoveryProvider, ModelDiscoveryResponse } from '../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from './bridgeResolver'
import { readRexConfigStrict } from './configStore'

type FetchLike = typeof fetch

function objectSection(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

export async function discoverAiModelsWithPolicy(
  provider: ModelDiscoveryProvider,
  setupEndpoint?: string
): Promise<ModelDiscoveryResponse> {
  let config: Record<string, unknown>
  try {
    config = readRexConfigStrict()
  } catch {
    return { ok: false, models: [], error: 'Model discovery configuration could not be read' }
  }
  const section = objectSection(provider === 'ollama' ? config.ollama : config.openai)
  const endpoint = setupEndpoint ?? (typeof section.base_url === 'string' ? section.base_url : '')
  if (objectSection(config.model_routing).llm_routing_mode !== 'local_only') {
    return discoverAiModelsAtEndpoint(provider, endpoint)
  }

  const unavailable = { ok: false, models: [], error: 'Local model inventory is unavailable.' }
  try {
    return await new Promise<ModelDiscoveryResponse>((resolve) => {
      const child = execFile(
        resolvePythonCommand(),
        [resolveBridgePath('rex_local_model_discovery_bridge.py')],
        { ...bridgeSpawnOptions(), timeout: 12000, maxBuffer: 2 * 1024 * 1024 },
        (error, stdout) => {
          if (error) return resolve(unavailable)
          try {
            const result = JSON.parse(stdout) as ModelDiscoveryResponse | null
            if (result?.ok === false && typeof result.error === 'string') {
              return resolve({ ok: false, models: [], error: result.error })
            }
            if (result?.ok === true && Array.isArray(result.models) &&
                result.models.every((model) => typeof model === 'string')) {
              return resolve({ ok: true, models: result.models })
            }
          } catch {
            // An unusable response is indistinguishable from an unavailable inventory.
          }
          resolve(unavailable)
        }
      )
      child.stdin?.on('error', () => resolve(unavailable))
      child.stdin?.end(JSON.stringify({
        provider,
        endpoint,
        useOllamaCloud: section.use_cloud != null && section.use_cloud !== false
      }))
    })
  } catch {
    return unavailable
  }
}

function providerLabel(provider: ModelDiscoveryProvider): string {
  return provider === 'ollama' ? 'Ollama' : 'LM Studio'
}

function validatedBaseUrl(
  provider: ModelDiscoveryProvider,
  endpoint: string
): { ok: true; value: URL } | { ok: false; error: string } {
  const label = providerLabel(provider)
  if (!endpoint.trim()) {
    return { ok: false, error: `${label} model discovery endpoint is not configured` }
  }
  try {
    const url = new URL(endpoint.trim())
    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
      return { ok: false, error: `${label} model discovery endpoint must use HTTP or HTTPS` }
    }
    if (url.search || url.hash) {
      return { ok: false, error: `${label} model discovery endpoint must not include a query or fragment` }
    }
    return { ok: true, value: url }
  } catch {
    return { ok: false, error: `${label} model discovery endpoint must use HTTP or HTTPS` }
  }
}

function discoveryUrl(provider: ModelDiscoveryProvider, base: URL): string {
  const url = new URL(base.toString())
  const suffix = provider === 'ollama' ? '/api/tags' : '/models'
  url.pathname = `${url.pathname.replace(/\/+$/, '')}${suffix}`
  return url.toString()
}

function uniqueNonblank(values: unknown[]): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const value of values) {
    if (typeof value !== 'string') continue
    const trimmed = value.trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    result.push(trimmed)
  }
  return result
}

function parseModels(
  provider: ModelDiscoveryProvider,
  payload: unknown
): string[] | null {
  if (!payload || typeof payload !== 'object') return null
  const source = payload as Record<string, unknown>
  const rows = provider === 'ollama' ? source.models : source.data
  if (!Array.isArray(rows)) return null
  const field = provider === 'ollama' ? 'name' : 'id'
  return uniqueNonblank(
    rows.map((row) =>
      row && typeof row === 'object' ? (row as Record<string, unknown>)[field] : null
    )
  )
}

export async function discoverAiModelsAtEndpoint(
  provider: ModelDiscoveryProvider,
  endpoint: string,
  fetchImpl: FetchLike = globalThis.fetch,
  timeoutMs = 5000
): Promise<ModelDiscoveryResponse> {
  const validated = validatedBaseUrl(provider, endpoint)
  if (!validated.ok) return { ok: false, models: [], error: validated.error }

  const label = providerLabel(provider)
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const response = await fetchImpl(discoveryUrl(provider, validated.value), {
      method: 'GET',
      headers: { Accept: 'application/json' },
      signal: controller.signal
    })
    if (!response.ok) {
      return {
        ok: false,
        models: [],
        error: `${label} model discovery failed (HTTP ${response.status})`
      }
    }

    let payload: unknown
    try {
      payload = await response.json()
    } catch {
      return { ok: false, models: [], error: `${label} returned an invalid model list` }
    }
    const models = parseModels(provider, payload)
    if (models === null) {
      return { ok: false, models: [], error: `${label} returned an invalid model list` }
    }
    return { ok: true, models }
  } catch {
    return {
      ok: false,
      models: [],
      error: `Unable to reach configured ${label} endpoint`
    }
  } finally {
    clearTimeout(timeout)
  }
}
