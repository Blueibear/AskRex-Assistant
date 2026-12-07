export const storedAutomationLabels = {
  triggers: 'Saved triggers',
  notifications: 'Saved notification settings',
  both: 'Saved triggers and notification settings'
} as const

export type StoredAgentAutomation = keyof typeof storedAutomationLabels

export const draftAutomationFields = {
  manualTrigger: { name: 'manual trigger', group: 'trigger settings' },
  inboxNotice: { name: 'Inbox notification', group: 'notification settings' }
} as const

export type AgentDraftAutomationField = keyof typeof draftAutomationFields

export function isStoredAutomation(value: unknown): value is StoredAgentAutomation {
  return value === 'triggers' || value === 'notifications' || value === 'both'
}
