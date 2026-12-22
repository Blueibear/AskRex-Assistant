import React, { Children, isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AgentDraftLifecycle } from './AgentDraftLifecycle'
import { AgentDraftReferences } from './AgentDraftReferences'
import { DisabledMcpDrafts } from './AgentWorkspaceAccess'

const hooks = vi.hoisted(() => {
  const values = new Map<number, unknown>()
  const effects: (() => void)[] = []
  function dependenciesChanged(previous: readonly unknown[] | undefined, next: readonly unknown[]): boolean {
    return !previous || previous.length !== next.length || next.some((value, index) => !Object.is(value, previous[index]))
  }
  const state = { cursor: 0, values, effects, dependenciesChanged, scheduleEffect }
  function scheduleEffect(effect: () => void | (() => void), deps: readonly unknown[]): void {
    const index = state.cursor++
    const previous = values.get(index) as { deps: readonly unknown[]; cleanup?: () => void } | undefined
    if (!previous || dependenciesChanged(previous.deps, deps)) {
      effects.push(() => {
        previous?.cleanup?.()
        values.set(index, { deps, cleanup: effect() })
      })
    }
  }
  return state
})

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useState<T>(initial: T) {
    const index = hooks.cursor++
    if (!hooks.values.has(index)) hooks.values.set(index, initial)
    return [hooks.values.get(index), (value: React.SetStateAction<T>) => {
      const next = typeof value === 'function' ? (value as (previous: T) => T)(hooks.values.get(index) as T) : value
      hooks.values.set(index, next)
    }]
  },
  useRef<T>(current: T) {
    const index = hooks.cursor++
    if (!hooks.values.has(index)) hooks.values.set(index, { current })
    return hooks.values.get(index)
  },
  useMemo<T>(create: () => T, deps: readonly unknown[]) {
    const index = hooks.cursor++
    const previous = hooks.values.get(index) as { deps: readonly unknown[]; value: T } | undefined
    if (previous && !hooks.dependenciesChanged(previous.deps, deps)) return previous.value
    const value = create()
    hooks.values.set(index, { deps, value })
    return value
  },
  useLayoutEffect: hooks.scheduleEffect,
  useEffect: hooks.scheduleEffect
}))

beforeEach(() => {
  vi.stubGlobal('document', { hidden: false, hasFocus: () => true })
})

afterEach(() => {
  hooks.values.clear()
  hooks.effects.length = 0
  vi.unstubAllGlobals()
})

function find<Props>(node: ReactNode, select: (element: ReactElement) => boolean): Props {
  let match: ReactElement | undefined
  function visit(children: ReactNode): void {
    Children.forEach(children, child => {
      if (match || !isValidElement<{ children?: ReactNode }>(child)) return
      if (select(child)) match = child
      else visit(child.props.children)
    })
  }
  visit(node)
  if (!match) throw new Error('Expected control in agent draft lifecycle')
  return match.props as Props
}

function renderWithHooks(render: () => ReactElement | null): ReactElement | null {
  hooks.cursor = 0
  const tree = render()
  if (hooks.effects.length === 0) return tree
  for (const effect of hooks.effects.splice(0)) effect()
  return renderWithHooks(render)
}

function renderLifecycle(props: Parameters<typeof AgentDraftLifecycle>[0]): ReactElement | null {
  return renderWithHooks(() => AgentDraftLifecycle(props))
}

it('withholds a catalog delivered after the Settings document loses focus', async () => {
  const catalog = { status: 'ready', tools: ['private_tool'], resources: null, prompts: null, rejected: 0 }
  let finishReview!: (value: typeof catalog) => void
  const reviewMcpCatalog = vi.fn()
    .mockImplementationOnce(() => new Promise(resolve => { finishReview = resolve }))
    .mockResolvedValue(catalog)
  const listMcpDrafts = vi.fn()
    .mockResolvedValueOnce({ status: 'ready', visit: 1, drafts: [{ serverId: 'saved', transport: 'http' }] })
    .mockResolvedValueOnce({ status: 'ready', visit: 2, drafts: [{ serverId: 'saved', transport: 'http' }] })
  const cancelMcpDraftOperation = vi.fn().mockResolvedValue(undefined)
  const windowFixture = Object.assign(new EventTarget(), { rex: { listMcpDrafts, reviewMcpCatalog, cancelMcpDraftOperation } })
  const documentFixture = Object.assign(new EventTarget(), { hidden: false, hasFocus: vi.fn(() => true) })
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', windowFixture)
  vi.stubGlobal('document', documentFixture)
  const render = () => renderWithHooks(() => DisabledMcpDrafts({ scope: 'project' }))
  const inspect = () => find<{ onClick(): void }>(render(), element =>
    element.type === 'button' && (element.props as Record<string, unknown>)['aria-label'] === 'Inspect catalog for saved')

  render()
  await Promise.resolve()
  const earlierControl = inspect()
  earlierControl.onClick()
  expect(renderToStaticMarkup(render())).toContain('Reading catalog')
  documentFixture.hasFocus.mockReturnValue(false)
  finishReview(catalog)
  await Promise.resolve()
  await Promise.resolve()
  expect(renderToStaticMarkup(render())).not.toContain('private_tool')

  documentFixture.hasFocus.mockReturnValue(true)
  windowFixture.dispatchEvent(new Event('focus'))
  await Promise.resolve()
  expect(cancelMcpDraftOperation).toHaveBeenCalledWith(listMcpDrafts.mock.calls[0][1])
  earlierControl.onClick()
  expect(reviewMcpCatalog).toHaveBeenCalledTimes(1)
  inspect().onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('private_tool'))
  expect(reviewMcpCatalog).toHaveBeenLastCalledWith('project', 'saved', 2, expect.any(Number))
})

it('cancels a pending MCP draft list when the Settings panel leaves its workspace', async () => {
  let finishList!: (value: unknown) => void
  const listMcpDrafts = vi.fn()
    .mockImplementationOnce(() => new Promise(resolve => { finishList = resolve }))
    .mockResolvedValueOnce({ status: 'ready', visit: 2, drafts: [] })
  const cancelMcpDraftOperation = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { listMcpDrafts, cancelMcpDraftOperation } }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { hidden: false, hasFocus: () => true }))
  vi.stubGlobal('React', React)
  const render = (scope: string) => renderWithHooks(() => DisabledMcpDrafts({ scope }))

  render('first')
  const oldRequestId = listMcpDrafts.mock.calls[0][1]
  render('second')
  expect(cancelMcpDraftOperation).toHaveBeenCalledExactlyOnceWith(oldRequestId)
  expect(listMcpDrafts.mock.calls[1][1]).not.toBe(oldRequestId)
  finishList({ status: 'ready', visit: 1, drafts: [{ serverId: 'old-draft', transport: 'http' }] })
  await Promise.resolve()
  const markup = renderToStaticMarkup(render('second'))
  expect(markup).toContain('No disabled MCP drafts in this workspace.')
  expect(markup).not.toContain('old-draft')
})

it('retires an unconfirmed creation form and refreshes the saved drafts without resubmitting', async () => {
  const createAgentDraft = vi.fn().mockResolvedValue({ status: 'unavailable' })
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { createAgentDraft } }))
  function render(): ReactElement | null {
    return renderLifecycle({ agents: [], scopes: ['project'], disabled: false, reload })
  }
  function openForm(): void {
    find<{ onClick(): void }>(render(), element =>
      element.type === 'button' && (element.props as { children?: ReactNode }).children === 'New agent draft').onClick()
  }

  openForm()
  for (const value of ['Reading assistant', 'Summarize documents', 'Use short sentences']) {
    find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
      element.type === 'input' && (element.props as { value?: string }).value === '').onChange({ target: { value } })
  }
  const form = find<{ onSubmit(event: { preventDefault(): void }): void }>(render(), element => element.type === 'form')
  const event = { preventDefault: vi.fn() }
  form.onSubmit(event)
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('Check the agent list before creating another draft.'))
  expect(reload).toHaveBeenCalledOnce()
  expect(renderToStaticMarkup(render())).not.toContain('Review new draft')
  openForm()
  expect(renderToStaticMarkup(render())).toContain('Review new draft')
  form.onSubmit(event)
  expect(createAgentDraft).toHaveBeenCalledOnce()
})

it('opens native creation review with the current workspace and form values', () => {
  const createAgentDraft = vi.fn(() => new Promise(() => {}))
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { createAgentDraft } }))
  const render = () => renderLifecycle({
    agents: [], scopes: ['project', 'personal'], disabled: false, reload: async () => {}
  })
  const event = { preventDefault: vi.fn() }
  const select = () => find<{ onChange(event: { target: { value: string } }): void }>(
    render(), element => element.type === 'select'
  )
  const edit = (value: string) => ({ target: { value } })
  const form = () => find<{ onSubmit(event: { preventDefault(): void }): void }>(
    render(), element => element.type === 'form'
  )
  const inputWith = (value: string) => find<{ onChange(event: { target: { value: string } }): void }>(
    render(), element => element.type === 'input' && (element.props as { value?: string }).value === value
  )

  find<{ onClick(): void }>(render(), element =>
    element.type === 'button' && (element.props as { children?: ReactNode }).children === 'New agent draft').onClick()
  select().onChange(edit('project'))
  for (const value of ['Reading assistant', 'Summarize documents', 'Use short sentences']) {
    inputWith('').onChange(edit(value))
  }
  const oldForm = form()
  const purpose = inputWith('Summarize documents')
  const instructions = inputWith('Use short sentences')
  purpose.onChange(edit('Summarize reports'))
  instructions.onChange(edit('Use short paragraphs'))
  select().onChange(edit('personal'))

  oldForm.onSubmit(event)
  expect(createAgentDraft).not.toHaveBeenCalled()
  form().onSubmit(event)
  expect(createAgentDraft).toHaveBeenCalledExactlyOnceWith(
    'personal', expect.any(String), 'Reading assistant', 'Summarize reports', 'Use short paragraphs'
  )
})

it('reviews a draft rename only from the current name and Settings visit', () => {
  const renameAgentDraft = vi.fn().mockResolvedValue({ status: 'cancelled' })
  const reload = vi.fn().mockResolvedValue(undefined)
  const windowFixture = Object.assign(new EventTarget(), { rex: { renameAgentDraft } })
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', windowFixture)
  const draft = { agentId: 'reader', scope: 'project', revision: 'r1', name: 'Reader', lifecycle: 'draft' as const }
  const render = (): ReactElement | null => renderLifecycle({ agents: [draft], scopes: ['project'], disabled: false, reload })
  const input = () => find<{ onChange(event: { target: { value: string } }): void }>(render(), element => element.type === 'input')
  const form = () => find<{ onSubmit(event: { preventDefault(): void }): void }>(render(), element => element.type === 'form')
  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: draft.agentId } })

  input().onChange({ target: { value: 'Earlier name' } })
  const oldForm = form()
  input().onChange({ target: { value: 'Current name' } })
  const currentForm = form()
  const event = { preventDefault: vi.fn() }
  oldForm.onSubmit(event)
  expect(renameAgentDraft).not.toHaveBeenCalled()

  windowFixture.dispatchEvent(new Event('blur'))
  currentForm.onSubmit(event)
  form()
  currentForm.onSubmit(event)
  expect(renameAgentDraft).not.toHaveBeenCalled()

  form().onSubmit(event)
  expect(renameAgentDraft).toHaveBeenCalledExactlyOnceWith(
    draft.agentId, draft.scope, draft.revision, expect.any(String), 'Current name'
  )
})

it('requires a fresh private draft editor after an unconfirmed save', async () => {
  const getAgentDraftText = vi.fn()
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Old purpose' })
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Independently read purpose' })
  const setAgentDraftText = vi.fn().mockRejectedValue(new Error('Interrupted readback'))
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { getAgentDraftText, setAgentDraftText } }))
  function render(): ReactElement | null {
    return renderLifecycle({ agents: [{ agentId: 'reader', scope: 'project', revision: 'r1',
      name: 'Reading assistant', lifecycle: 'draft' }], scopes: ['project'], disabled: false, reload })
  }
  function button(label: string): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      Children.toArray((element.props as { children?: ReactNode }).children).join('') === label)
  }
  function input(value: string): { onChange(event: { target: { value: string } }): void } {
    return find(render(), element => element.type === 'input' && (element.props as { value?: string }).value === value)
  }
  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: 'reader' } })
  button('Edit purpose').onClick()
  await vi.waitFor(() => input('Old purpose'))
  const retiredInput = input('Old purpose')
  retiredInput.onChange({ target: { value: 'Requested purpose' } })
  const retiredForm = find<{ onSubmit(event: { preventDefault(): void }): void }>(render(), element =>
    element.type === 'form' &&
    Children.toArray((element.props as { children?: ReactNode }).children).some(child =>
      isValidElement(child) && (child.props as { children?: ReactNode }).children === 'Close editor'))
  const retiredClose = button('Close editor')
  const event = { preventDefault: vi.fn() }
  retiredForm.onSubmit(event)
  await vi.waitFor(() => expect(find<{ children: string }>(render(), element =>
    (element.props as { role?: string }).role === 'status').children).toMatch(/could not confirm/))
  expect(reload).toHaveBeenCalledOnce()
  button('Edit purpose').onClick()
  await vi.waitFor(() => input('Independently read purpose'))
  retiredForm.onSubmit(event)
  expect(setAgentDraftText).toHaveBeenCalledOnce()
  retiredInput.onChange({ target: { value: 'Retired private text' } })
  retiredClose.onClick()
  expect(input('Independently read purpose')).toBeDefined()
})

it.each([
  { label: 'purpose', field: 'purpose', method: 'setAgentDraftText',
    saved: 'Original purpose', first: 'Earlier purpose', latest: 'Current purpose', expected: ['purpose', 'Current purpose'] },
  { label: 'run time limit', field: 'wallSeconds', method: 'setAgentDraftWallLimit',
    saved: 10, first: '20', latest: '30', expected: [30] }
])('reviews only the latest $label in the current draft editor', async ({ label, field, method, saved, first, latest, expected }) => {
  const getAgentDraftText = vi.fn().mockResolvedValue({ status: 'ready', [field]: saved })
  const submitForReview = vi.fn().mockResolvedValue({ status: 'cancelled' })
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { getAgentDraftText, [method]: submitForReview } }))
  const draft = { agentId: 'reader', scope: 'project', revision: 'r1', name: 'Reader', lifecycle: 'draft' as const }
  const render = (): ReactElement | null => renderLifecycle({ agents: [draft], scopes: ['project'], disabled: false, reload })
  const input = (value: string) => find<{ onChange(event: { target: { value: string } }): void }>(render(),
    element => element.type === 'input' && (element.props as { value?: string }).value === value)
  const form = () => find<{ onSubmit(event: { preventDefault(): void }): void }>(render(), element =>
    element.type === 'form' && Children.toArray((element.props as { children?: ReactNode }).children).some(child =>
      isValidElement(child) && Children.toArray((child.props as { children?: ReactNode }).children).join('') === `Review ${label}`))
  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: draft.agentId } })
  find<{ onClick(): void }>(render(), element =>
    element.type === 'button' &&
    Children.toArray((element.props as { children?: ReactNode }).children).join('') === `Edit ${label}`).onClick()
  const original = await vi.waitFor(() => input(String(saved)))
  original.onChange({ target: { value: first } })
  const queuedForm = form()
  input(first).onChange({ target: { value: latest } })
  const event = { preventDefault: vi.fn() }
  queuedForm.onSubmit(event)
  expect(submitForReview).not.toHaveBeenCalled()
  form().onSubmit(event)
  expect(submitForReview).toHaveBeenCalledExactlyOnceWith(
    draft.agentId, draft.scope, draft.revision, expect.any(String), ...expected
  )
})

it('retires private draft previews when the current revision changes or the editor becomes disabled', async () => {
  let resolvePreview!: (value: { status: 'ready'; purpose: string }) => void
  const getAgentDraftText = vi.fn()
    .mockImplementationOnce(() => new Promise(resolve => { resolvePreview = resolve }))
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Current purpose' })
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Fresh purpose' })
  const cancelAgentDraftConfirmation = vi.fn().mockResolvedValue(undefined)
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { getAgentDraftText, cancelAgentDraftConfirmation } }))
  let revision = 'r1'
  let disabled = false
  function render(): ReactElement | null {
    return renderLifecycle({ agents: [{ agentId: 'reader', scope: 'project', revision,
      name: 'Reading assistant', lifecycle: 'draft' }], scopes: ['project'], disabled, reload })
  }
  function editPurpose(): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      Children.toArray((element.props as { children?: ReactNode }).children).join('') === 'Edit purpose')
  }

  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: 'reader' } })
  const retiredButton = editPurpose()
  retiredButton.onClick()
  const retiredRequest = getAgentDraftText.mock.calls[0][3]
  revision = 'r2'
  expect(renderToStaticMarkup(render())).not.toContain('Loading draft settings')
  expect(cancelAgentDraftConfirmation).toHaveBeenCalledExactlyOnceWith(retiredRequest)
  retiredButton.onClick()
  expect(getAgentDraftText).toHaveBeenCalledOnce()
  editPurpose().onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('Current purpose'))
  resolvePreview({ status: 'ready', purpose: 'Retired private purpose' })
  await Promise.resolve()
  expect(renderToStaticMarkup(render())).toContain('Current purpose')

  disabled = true
  expect(renderToStaticMarkup(render())).not.toContain('Current purpose')
  disabled = false
  expect(renderToStaticMarkup(render())).not.toContain('Current purpose')
  editPurpose().onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('Fresh purpose'))
})

it('reviews draft automation settings and retires a stale editor', async () => {
  const getAgentDraftText = vi.fn().mockResolvedValue({ status: 'ready', manualTrigger: false, inboxNotice: null })
  const setAgentDraftAutomation = vi.fn().mockResolvedValue({ status: 'cancelled' })
  const reload = vi.fn().mockResolvedValue(undefined)
  const desktop = new EventTarget()
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(desktop, { rex: { getAgentDraftText, setAgentDraftAutomation } }))
  const draft = { agentId: 'reader', scope: 'project', revision: 'r1', name: 'Reader', lifecycle: 'draft' as const }
  const render = (): ReactElement | null => renderLifecycle({ agents: [draft], scopes: ['project'], disabled: false, reload })
  const button = (label: string): { onClick(): void } => find(render(), element => element.type === 'button' &&
    Children.toArray((element.props as { children?: ReactNode }).children).join('') === label)
  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: draft.agentId } })
  button('Edit draft trigger settings').onClick()
  const retired = await vi.waitFor(() => button('Review adding manual trigger'))
  expect(renderToStaticMarkup(render())).toContain('Draft settings stay inactive.')
  desktop.dispatchEvent(new Event('blur'))
  retired.onClick()
  expect(setAgentDraftAutomation).not.toHaveBeenCalled()
  button('Edit draft notification settings').onClick()
  const review = await vi.waitFor(() => button('Review removing existing notification settings'))
  review.onClick()
  await vi.waitFor(() => expect(setAgentDraftAutomation).toHaveBeenCalledExactlyOnceWith(
    draft.agentId, draft.scope, draft.revision, expect.any(String), 'inboxNotice', false
  ))
  expect(reload).not.toHaveBeenCalled()
})

it.each(['workspace', 'revision', 'disabled'])('retires a native draft save when the %s changes', async change => {
  let finishReview!: (value: unknown) => void
  const getAgentDraftText = vi.fn().mockResolvedValue({ status: 'ready', clockAllowed: false })
  const setAgentDraftClock = vi.fn().mockImplementationOnce(() => new Promise(resolve => { finishReview = resolve }))
  const cancelAgentDraftConfirmation = vi.fn().mockResolvedValue(undefined)
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), {
    rex: { getAgentDraftText, setAgentDraftClock, cancelAgentDraftConfirmation }
  }))
  const draft = { agentId: 'reader', scope: 'project', revision: 'r1', name: 'Reader', lifecycle: 'draft' as const }
  let current = draft
  let disabled = false
  function render(): ReactElement | null {
    return renderLifecycle({ agents: [current], scopes: ['project', 'other'], disabled, reload })
  }
  function button(label: string): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      Children.toArray((element.props as { children?: ReactNode }).children).join('') === label)
  }

  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: 'reader' } })
  button('Review local clock access').onClick()
  const review = await vi.waitFor(() => button('Review allowing clock access'))
  review.onClick()
  expect(setAgentDraftClock).toHaveBeenCalledOnce()
  const requestId = setAgentDraftClock.mock.calls[0][3]

  if (change === 'workspace') current = { ...draft, scope: 'other' }
  if (change === 'revision') current = { ...draft, revision: 'r2' }
  if (change === 'disabled') disabled = true
  expect(renderToStaticMarkup(render())).not.toContain('aria-busy="true"')
  expect(cancelAgentDraftConfirmation).toHaveBeenCalledExactlyOnceWith(requestId)

  finishReview({ status: 'ready', draft: { ...draft, revision: 'saved' } })
  await Promise.resolve()
  expect(reload).not.toHaveBeenCalled()
  expect(renderToStaticMarkup(render())).not.toContain('Draft clock setting saved.')
  disabled = false
  review.onClick()
  expect(setAgentDraftClock).toHaveBeenCalledOnce()
  button('Review local clock access').onClick()
  expect(getAgentDraftText).toHaveBeenLastCalledWith(current.agentId, current.scope, current.revision, expect.any(String))
  const saved = { ...current, revision: 'saved-current' }
  setAgentDraftClock.mockResolvedValueOnce({ status: 'ready', draft: saved })
  reload.mockImplementationOnce(async () => { current = saved; render() })
  const currentReview = await vi.waitFor(() => button('Review allowing clock access'))
  currentReview.onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('Draft clock setting saved.'))
  expect(reload).toHaveBeenCalledOnce()
  expect(cancelAgentDraftConfirmation).toHaveBeenCalledExactlyOnceWith(requestId)
})

it('requires a new private draft preview after the desktop window loses focus', async () => {
  const getAgentDraftText = vi.fn()
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Private purpose' })
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Refreshed purpose' })
  const reload = vi.fn().mockResolvedValue(undefined)
  const desktop = new EventTarget()
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(desktop, { rex: { getAgentDraftText } }))
  let focused = true
  vi.stubGlobal('document', { hidden: false, hasFocus: () => focused })
  function render(): ReactElement | null {
    return renderLifecycle({ agents: [{ agentId: 'reader', scope: 'project', revision: 'r1',
      name: 'Reading assistant', lifecycle: 'draft' }], scopes: ['project'], disabled: false, reload })
  }
  function editPurpose(): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      Children.toArray((element.props as { children?: ReactNode }).children).join('') === 'Edit purpose')
  }
  find<{ onChange(event: { target: { value: string } }): void }>(render(), element =>
    element.type === 'select').onChange({ target: { value: 'reader' } })
  const retiredButton = editPurpose()
  retiredButton.onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('Private purpose'))
  focused = false
  desktop.dispatchEvent(new Event('blur'))
  focused = true
  retiredButton.onClick()
  expect(getAgentDraftText).toHaveBeenCalledOnce()
  expect(renderToStaticMarkup(render())).not.toContain('Private purpose')
  focused = false
  editPurpose().onClick()
  expect(getAgentDraftText).toHaveBeenCalledOnce()
  focused = true
  editPurpose().onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain('Refreshed purpose'))
})

const referenceReview = {
  status: 'ready', capabilities: 'resolved', skills: 'none', model: 'local_policy',
  configuredModel: 'matches_configuration', residentModel: 'ready',
  runtimePolicy: 'supported', storedAutomation: 'both', removableCapabilities: ['time_now']
}

it.each(['approval', 'delegation'])('shows an unsupported saved %s policy as a read-only blocker', async policy => {
  const inspectAgentDraftReferences = vi.fn().mockResolvedValue({
    ...referenceReview, runtimePolicy: 'blocked', [`${policy}PolicyBlocked`]: true
  })
  const clearPolicy = vi.fn()
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { inspectAgentDraftReferences } }))
  function render(): ReactElement | null {
    return renderWithHooks(() => AgentDraftReferences({ agent: { agentId: 'reader', scope: 'project',
      revision: 'r1', name: 'Reading assistant', lifecycle: 'draft' }, disabled: false,
    addProcedure: vi.fn(), removeProcedure: vi.fn(), removeCapability: vi.fn(),
    removeObsoleteProcedures: vi.fn(), clearAutomation: vi.fn(), clearPolicy }))
  }
  find<{ onClick(): void }>(render(), element => element.type === 'button' &&
    (element.props as { children?: ReactNode }).children === 'Check draft references').onClick()
  await vi.waitFor(() => expect(renderToStaticMarkup(render())).toContain(`Saved ${policy} policy is unsupported.`))
  expect(renderToStaticMarkup(render())).not.toContain(`Review removal of ${policy} policy`)
  expect(clearPolicy).not.toHaveBeenCalled()
})

it.each(['registered', 'unrecognized', 'obsolete', 'automation', 'policy',
  'resourceLimits', 'readRetries', 'privateMemory', 'delegation'] as const)(
  'uses only the latest draft reference check for %s removal', async category => {
  let finishReview!: (value: unknown) => void
  const review = {
    ...referenceReview,
    ...(category === 'unrecognized' && { capabilities: 'unknown_capability', unknownAllowanceCount: 2 }),
    ...(category === 'obsolete' && { skills: 'unavailable', obsoleteProcedureCount: 1 }),
    ...(category === 'policy' && { runtimePolicy: 'blocked', unsupportedPolicies: ['verification'] }),
    ...((category === 'resourceLimits' || category === 'readRetries' || category === 'privateMemory') &&
      { runtimePolicy: 'blocked', unsupportedPolicies: [category] }),
    ...(category === 'delegation' &&
      { runtimePolicy: 'blocked', delegationPolicyBlocked: true, unsupportedPolicies: [category] })
  }
  const inspectAgentDraftReferences = vi.fn().mockResolvedValueOnce(review)
    .mockImplementationOnce(() => new Promise(resolve => { finishReview = resolve }))
  const removeCapability = vi.fn()
  const removeObsoleteProcedures = vi.fn()
  const clearAutomation = vi.fn()
  const clearPolicy = vi.fn()
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { rex: { inspectAgentDraftReferences } }))
  function render(): ReactElement | null {
    return renderWithHooks(() => AgentDraftReferences({ agent: { agentId: 'reader', scope: 'project',
      revision: 'r1', name: 'Reading assistant', lifecycle: 'draft' }, disabled: false,
    addProcedure: vi.fn(), removeProcedure: vi.fn(), removeCapability, removeObsoleteProcedures, clearAutomation, clearPolicy }))
  }
  function checkReferences(): void {
    find<{ onClick(): void }>(render(), element => element.type === 'button' &&
      (element.props as { children?: ReactNode }).children === 'Check draft references').onClick()
  }
  function remove(): { onClick(): void } {
    const labels = {
      registered: 'Review removal', unrecognized: 'Review unrecognized allowances',
      obsolete: 'Review obsolete references', automation: 'Review automation removal',
      policy: 'Review removal of verification policy',
      resourceLimits: 'Review removal of unsupported resource limits',
      readRetries: 'Review removal of unsupported retry settings',
      privateMemory: 'Review removal of unsupported private memory settings',
      delegation: 'Review removal of unsupported delegation settings'
    }
    return find(render(), element => element.type === 'button' && (category === 'registered'
      ? (element.props as { 'aria-label'?: string })['aria-label'] === 'Review removing time_now'
      : (element.props as { children?: ReactNode }).children === labels[category]))
  }
  checkReferences()
  await vi.waitFor(() => remove())
  expect(renderToStaticMarkup(render())).toContain('Saved triggers and notification settings')
  expect(renderToStaticMarkup(render())).toContain('Stored only.')
  const retired = remove()
  checkReferences()
  retired.onClick()
  expect(removeCapability).not.toHaveBeenCalled()
  expect(removeObsoleteProcedures).not.toHaveBeenCalled()
  expect(clearAutomation).not.toHaveBeenCalled()
  expect(clearPolicy).not.toHaveBeenCalled()
  finishReview(review)
  await vi.waitFor(() => remove())
  retired.onClick()
  expect(removeCapability).not.toHaveBeenCalled()
  expect(removeObsoleteProcedures).not.toHaveBeenCalled()
  expect(clearAutomation).not.toHaveBeenCalled()
  expect(clearPolicy).not.toHaveBeenCalled()
  remove().onClick()
  if (category === 'obsolete') {
    expect(removeObsoleteProcedures).toHaveBeenCalledExactlyOnceWith()
    expect(removeCapability).not.toHaveBeenCalled()
  } else if (category === 'automation') {
    expect(clearAutomation).toHaveBeenCalledExactlyOnceWith()
    expect(removeCapability).not.toHaveBeenCalled()
    expect(removeObsoleteProcedures).not.toHaveBeenCalled()
  } else if (category === 'policy') {
    expect(clearPolicy).toHaveBeenCalledExactlyOnceWith('verification')
  } else if (category === 'resourceLimits' || category === 'readRetries' || category === 'privateMemory' ||
    category === 'delegation') {
    expect(clearPolicy).toHaveBeenCalledExactlyOnceWith(category)
  } else {
    expect(removeCapability).toHaveBeenCalledExactlyOnceWith(category === 'registered' ? 'time_now' : null)
    expect(removeObsoleteProcedures).not.toHaveBeenCalled()
  }
})

it.each(['blur', 'disabled'])('retires reference reads and controls on %s', async retirement => {
  let finishRead!: (value: unknown) => void
  const inspectAgentDraftReferences = vi.fn().mockResolvedValueOnce(referenceReview)
    .mockImplementationOnce(() => new Promise(resolve => { finishRead = resolve }))
    .mockResolvedValueOnce(referenceReview)
  const removeCapability = vi.fn()
  const cancelAgentDraftConfirmation = vi.fn().mockResolvedValue(undefined)
  const desktop = new EventTarget()
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', Object.assign(desktop, { rex: { inspectAgentDraftReferences, cancelAgentDraftConfirmation } }))
  let disabled = false
  function render(): ReactElement | null {
    return renderWithHooks(() => AgentDraftReferences({ agent: { agentId: 'reader', scope: 'project',
      revision: 'r1', name: 'Reader', lifecycle: 'draft' }, disabled,
    addProcedure: vi.fn(), removeProcedure: vi.fn(), removeCapability, removeObsoleteProcedures: vi.fn(),
    clearAutomation: vi.fn(), clearPolicy: vi.fn() }))
  }
  function retire(): void {
    if (retirement === 'blur') desktop.dispatchEvent(new Event('blur'))
    else disabled = true
  }
  function check(): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      (element.props as { children?: ReactNode }).children === 'Check draft references')
  }
  function remove(): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      (element.props as { 'aria-label'?: string })['aria-label'] === 'Review removing time_now')
  }

  const retiredCheck = check()
  retiredCheck.onClick()
  const retiredRemove = await vi.waitFor(() => remove())
  retire()
  expect(renderToStaticMarkup(render())).not.toContain('Review removing time_now')
  disabled = false
  const currentCheck = check()
  retiredRemove.onClick()
  retiredCheck.onClick()
  expect(removeCapability).not.toHaveBeenCalled()
  expect(inspectAgentDraftReferences).toHaveBeenCalledOnce()

  currentCheck.onClick()
  const pendingId = inspectAgentDraftReferences.mock.calls[1][3]
  retire()
  expect(renderToStaticMarkup(render())).not.toContain('Checking draft references')
  expect(cancelAgentDraftConfirmation).toHaveBeenCalledExactlyOnceWith(pendingId)
  finishRead(referenceReview)
  await Promise.resolve()
  expect(renderToStaticMarkup(render())).not.toContain('Review removing time_now')

  disabled = false
  check().onClick()
  const currentRemove = await vi.waitFor(() => remove())
  currentRemove.onClick()
  expect(removeCapability).toHaveBeenCalledExactlyOnceWith('time_now')
})

it('retires the exact procedure entry on blur and submits only the current name', () => {
  const addProcedure = vi.fn()
  const removeProcedure = vi.fn()
  const desktop = new EventTarget()
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', desktop)
  const agent = { agentId: 'reader', scope: 'project', revision: 'r1', name: 'Reader', lifecycle: 'draft' } as const
  function render(): ReactElement | null {
    return renderWithHooks(() => AgentDraftReferences({ agent, disabled: false, addProcedure, removeProcedure,
      removeCapability: vi.fn(), removeObsoleteProcedures: vi.fn(), clearAutomation: vi.fn(), clearPolicy: vi.fn() }))
  }
  function enter(name: string): void {
    find<{ onChange(event: { target: { value: string } }): void }>(render(), element => element.type === 'input')
      .onChange({ target: { value: name } })
  }
  function form(): { onSubmit(event: { preventDefault(): void }): void } {
    return find(render(), element => element.type === 'form')
  }
  function removal(): { onClick(): void } {
    return find(render(), element => element.type === 'button' &&
      (element.props as { children?: ReactNode }).children === 'Review removing link')
  }
  const event = { preventDefault: vi.fn() }
  enter('Earlier procedure')
  const retired = form()
  const retiredRemoval = removal()
  desktop.dispatchEvent(new Event('blur'))
  retired.onSubmit(event)
  retiredRemoval.onClick()
  expect(addProcedure).not.toHaveBeenCalled()
  expect(removeProcedure).not.toHaveBeenCalled()
  expect(renderToStaticMarkup(render())).not.toContain('Earlier procedure')
  enter(' Current procedure ')
  const previousForm = form()
  const previousRemoval = removal()
  enter('Another procedure')
  enter(' Current procedure ')
  previousForm.onSubmit(event)
  previousRemoval.onClick()
  expect(addProcedure).not.toHaveBeenCalled()
  expect(removeProcedure).not.toHaveBeenCalled()
  form().onSubmit(event)
  expect(addProcedure).toHaveBeenCalledExactlyOnceWith('Current procedure')
  removal().onClick()
  expect(removeProcedure).toHaveBeenCalledExactlyOnceWith('Current procedure')
})

it('keeps draft reference controls drawn during inspection retired after it finishes', async () => {
  let finishRead!: (value: unknown) => void
  const inspectAgentDraftReferences = vi.fn().mockImplementationOnce(() => new Promise(resolve => { finishRead = resolve }))
  const addProcedure = vi.fn()
  const removeProcedure = vi.fn()
  const desktop = Object.assign(new EventTarget(), { rex: { inspectAgentDraftReferences } })
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', desktop)
  const agent = { agentId: 'reader', scope: 'project', revision: 'r1', name: 'Reader', lifecycle: 'draft' } as const
  function render(): ReactElement | null {
    return renderWithHooks(() => AgentDraftReferences({ agent, disabled: false, addProcedure, removeProcedure,
      removeCapability: vi.fn(), removeObsoleteProcedures: vi.fn(), clearAutomation: vi.fn(), clearPolicy: vi.fn() }))
  }
  function button(label: string): { disabled: boolean; onClick(): void } {
    return find(render(), element => element.type === 'button'
      && (element.props as { children?: ReactNode }).children === label)
  }
  function submit(): { onSubmit(event: { preventDefault(): void }): void } {
    return find(render(), element => element.type === 'form')
  }
  const event = { preventDefault: vi.fn() }
  find<{ onChange(event: { target: { value: string } }): void }>(render(), element => element.type === 'input')
    .onChange({ target: { value: 'Current procedure' } })
  button('Check draft references').onClick()
  const pendingCheck = button('Check draft references')
  const pendingRemoval = button('Review removing link')
  const pendingSubmit = submit()
  expect(pendingCheck.disabled).toBe(true)
  expect(pendingRemoval.disabled).toBe(true)
  finishRead(referenceReview)
  await Promise.resolve()

  pendingSubmit.onSubmit(event)
  pendingRemoval.onClick()
  pendingCheck.onClick()
  expect(addProcedure).not.toHaveBeenCalled()
  expect(removeProcedure).not.toHaveBeenCalled()
  expect(inspectAgentDraftReferences).toHaveBeenCalledOnce()
  submit().onSubmit(event)
  expect(addProcedure).toHaveBeenCalledExactlyOnceWith('Current procedure')
})
