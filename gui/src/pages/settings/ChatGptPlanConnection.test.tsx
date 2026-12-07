import { isValidElement, type ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ChatGptPlanResult } from '../../types/ipc'
import { ChatGptPlanConnection } from './ChatGptPlanConnection'

const fixture = vi.hoisted(() => ({
  states: [] as unknown[], refs: [] as { current: unknown }[], state: 0, ref: 0,
  dispose: undefined as (() => void) | undefined,
}))

// Exercise the rendered controls without starting Electron or calling a real account.
vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useState<T>(initial: T) {
    const i = fixture.state++
    if (!(i in fixture.states)) fixture.states[i] = initial
    return [fixture.states[i], (value: unknown) => { fixture.states[i] = value }]
  },
  useRef<T>(initial: T) {
    const i = fixture.ref++
    return fixture.refs[i] ??= { current: initial }
  },
  useCallback<T>(callback: T) { return callback },
  useLayoutEffect(setup: () => () => void) { fixture.dispose ??= setup() },
}))

const account = 'a'.repeat(64)
const slug = 'test-model'
type Props = {
  children?: ReactNode
  onChange?: (event: { target: { value: string } }) => void
  onClick?: () => void
  'aria-label'?: string
  role?: string
}

function find(node: ReactNode, predicate: (props: Props) => boolean): Props | undefined {
  if (Array.isArray(node)) return (node as ReactNode[]).map(child => find(child, predicate)).find(Boolean)
  if (!isValidElement<Props>(node)) return undefined
  return predicate(node.props) ? node.props : find(node.props.children, predicate)
}

function render(): ReactNode {
  fixture.state = fixture.ref = 0
  return ChatGptPlanConnection()
}

function configure(reply: Promise<ChatGptPlanResult>) {
  vi.useFakeTimers()
  const document = Object.assign(new EventTarget(), { hidden: false })
  vi.stubGlobal('document', document)
  const chatGptPlan = vi.fn<(
    action: string, requestId: string, accountId: string, model: string, text: string,
  ) => Promise<ChatGptPlanResult>>(() => reply)
  const cancelChatGptPlan = vi.fn(async () => {})
  vi.stubGlobal('window', { rex: { chatGptPlan, cancelChatGptPlan } })
  fixture.states[0] = { status: 'connected', selected: account, accounts: [{ id: account, label: 'Test' }] }
  fixture.states[2] = { savedModel: slug, models: [{ slug, name: 'Test Model' }] }
  find(render(), props => Boolean(props.onChange) && typeof props.children === 'undefined')?.onChange?.({
    target: { value: 'Synthetic exact draft' },
  })
  const check = find(render(), props => props.children === 'Check included usage')
  expect(check?.onClick).toBeTypeOf('function')
  return { chatGptPlan, cancelChatGptPlan, document, check }
}

afterEach(() => {
  fixture.dispose?.()
  fixture.dispose = undefined
  fixture.states = []
  fixture.refs = []
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('shows an included-usage refusal without showing an ineligible reply or trying another route', async () => {
  const { chatGptPlan, check } = configure(Promise.resolve({
    status: 'submission_unavailable', reply: 'untrusted partial output',
  }))
  check?.onClick?.()
  check?.onClick?.()
  await Promise.resolve()
  expect(chatGptPlan).toHaveBeenCalledExactlyOnceWith('submit_text', expect.any(String), account, slug, 'Synthetic exact draft')
  const view = render()
  expect(find(view, props => props.role === 'status')?.children).toMatch(/could not verify included usage/)
  expect(find(view, props => props['aria-label'] === 'ChatGPT reply')).toBeUndefined()
})

it('renders a completed trusted reply as text and clears it when hidden', async () => {
  const { document, check } = configure(Promise.resolve({ status: 'completed', reply: '<b>Literal reply</b>' }))
  check?.onClick?.()
  await Promise.resolve()
  expect(find(render(), props => props['aria-label'] === 'ChatGPT reply')?.children).toBe('<b>Literal reply</b>')
  document.hidden = true
  document.dispatchEvent(new Event('visibilitychange'))
  expect(find(render(), props => props['aria-label'] === 'ChatGPT reply')).toBeUndefined()
})

it('retires a pending request and ignores its later reply and queued click', async () => {
  let finish!: (result: ChatGptPlanResult) => void
  const reply = new Promise<ChatGptPlanResult>(resolve => { finish = resolve })
  const { chatGptPlan, cancelChatGptPlan, document, check } = configure(reply)
  check?.onClick?.()
  document.hidden = true
  document.dispatchEvent(new Event('visibilitychange'))
  document.hidden = false
  check?.onClick?.()
  finish({ status: 'completed', reply: 'Late reply' })
  await reply
  expect(cancelChatGptPlan).toHaveBeenCalledExactlyOnceWith(chatGptPlan.mock.calls[0]?.[1])
  expect(chatGptPlan).toHaveBeenCalledOnce()
  expect(find(render(), props => props['aria-label'] === 'ChatGPT reply')).toBeUndefined()
})

it('retires composer controls across a hidden visit even when the exact draft is reentered', () => {
  const { chatGptPlan, document, check: oldCheck } = configure(Promise.resolve({ status: 'submission_unavailable' }))
  const textarea = () => find(render(), props => Boolean(props.onChange) && typeof props.children === 'undefined')
  const oldEdit = textarea()?.onChange
  const exactDraft = { target: { value: 'Synthetic exact draft' } }
  document.hidden = true
  document.dispatchEvent(new Event('visibilitychange'))
  document.hidden = false
  oldEdit?.(exactDraft)
  oldCheck?.onClick?.()
  expect(chatGptPlan).not.toHaveBeenCalled()

  textarea()?.onChange?.(exactDraft)
  oldCheck?.onClick?.()
  expect(chatGptPlan).not.toHaveBeenCalled()
  find(render(), props => props.children === 'Check included usage')?.onClick?.()
  expect(chatGptPlan).toHaveBeenCalledExactlyOnceWith('submit_text', expect.any(String), account, slug, exactDraft.target.value)
})

it('withholds a completed reply if the window is hidden before the visibility event', async () => {
  const { document, check } = configure(Promise.resolve({ status: 'completed', reply: 'Hidden reply' }))
  check?.onClick?.()
  document.hidden = true
  await Promise.resolve()
  expect(find(render(), props => props['aria-label'] === 'ChatGPT reply')).toBeUndefined()
})
