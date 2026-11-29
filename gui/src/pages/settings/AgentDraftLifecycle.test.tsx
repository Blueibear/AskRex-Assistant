import React, { Children, isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { AgentDraftLifecycle } from './AgentDraftLifecycle'

const hooks = vi.hoisted(() => ({ cursor: 0, values: new Map<number, unknown>() }))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useState<T>(initial: T) {
    const index = hooks.cursor++
    if (!hooks.values.has(index)) hooks.values.set(index, initial)
    return [hooks.values.get(index), (value: T) => hooks.values.set(index, value)]
  },
  useRef<T>(current: T) {
    const index = hooks.cursor++
    if (!hooks.values.has(index)) hooks.values.set(index, { current })
    return hooks.values.get(index)
  },
  useLayoutEffect: vi.fn()
}))

afterEach(() => {
  hooks.values.clear()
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

it('retires an unconfirmed creation form and refreshes the saved drafts without resubmitting', async () => {
  const createAgentDraft = vi.fn().mockResolvedValue({ status: 'unavailable' })
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', { rex: { createAgentDraft } })
  function render(): ReactElement | null {
    hooks.cursor = 0
    return AgentDraftLifecycle({ agents: [], scopes: ['project'], disabled: false, reload })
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

it('requires a fresh private draft editor after an unconfirmed save', async () => {
  const getAgentDraftText = vi.fn()
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Old purpose' })
    .mockResolvedValueOnce({ status: 'ready', purpose: 'Independently read purpose' })
  const setAgentDraftText = vi.fn().mockRejectedValue(new Error('Interrupted readback'))
  const reload = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('React', React)
  vi.stubGlobal('window', { rex: { getAgentDraftText, setAgentDraftText } })
  function render(): ReactElement | null {
    hooks.cursor = 0
    return AgentDraftLifecycle({ agents: [{ agentId: 'reader', scope: 'project', revision: 'r1',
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
