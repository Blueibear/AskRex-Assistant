import type { BrowserWindow } from 'electron'
import { registerChatHandlers } from './handlers/chat'
import { registerVoiceHandlers } from './handlers/voice'
import { registerMicrophoneForegroundHandlers } from './handlers/microphoneForeground'
import { registerTaskHandlers } from './handlers/tasks'
import { registerCalendarHandlers } from './handlers/calendar'
import { registerRemindersHandlers } from './handlers/reminders'
import { registerMemoriesHandlers } from './handlers/memories'
import { registerEmailHandlers } from './handlers/email'
import { registerSMSHandlers } from './handlers/sms'
import { registerNotificationHandlers } from './handlers/notifications'
import { registerSpeakerHandlers } from './handlers/speakers'
import { registerOutputRoutingHandlers } from './handlers/outputRouting'
import { registerContextPolicyHandlers } from './handlers/contextPolicy'
import { registerFileHandlers } from './handlers/files'
import { registerShoppingHandlers } from './handlers/shopping'
import { registerLogsHandlers } from './handlers/logs'
import { registerUsageHandlers } from './handlers/usage'
import { registerSettingsHandlers } from './handlers/settings'
import { registerIntegrationsHandlers } from './handlers/integrations'
import { registerSystemHandlers } from './handlers/system'
import { registerHistoryHandlers } from './handlers/history'
import { registerDevicesHandlers } from './handlers/devices'
import { registerQuickActionsHandlers } from './handlers/quickActions'
import { registerPairingHandlers } from './handlers/pairing'
import { registerProfileHandlers } from './handlers/profile'
import { registerChatGptPlanHandlers } from './handlers/chatGptPlan'
import { registerAgentWorkspaceHandlers } from './handlers/agentWorkspaces'
import { registerDesktopAgentHandlers } from './handlers/desktopAgent'
import type { ElectronSessionIdentity } from './sessionIdentity'

export function registerAuthenticatedIpcHandlers(
  mainWindow: BrowserWindow | null,
  session: ElectronSessionIdentity
): void {
  registerChatHandlers(session)
  registerVoiceHandlers(session)
  registerTaskHandlers(session, mainWindow)
  registerCalendarHandlers(session)
  registerRemindersHandlers(session)
  registerMemoriesHandlers(session, mainWindow)
  registerEmailHandlers(session)
  registerSMSHandlers(session)
  registerNotificationHandlers(mainWindow, session)
  registerSpeakerHandlers(session)
  registerOutputRoutingHandlers(session)
  registerFileHandlers(session)
  registerShoppingHandlers(session)
  registerLogsHandlers()
  registerUsageHandlers()
  registerSettingsHandlers(session)
  registerIntegrationsHandlers(session)
  registerSystemHandlers()
  registerHistoryHandlers(session)
  registerDevicesHandlers(session)
  registerQuickActionsHandlers(session)
  registerPairingHandlers(session)
  registerProfileHandlers(session)
  if (mainWindow) {
    registerMicrophoneForegroundHandlers(mainWindow)
    registerContextPolicyHandlers(mainWindow, session)
    registerChatGptPlanHandlers(mainWindow, session)
    registerAgentWorkspaceHandlers(mainWindow, session)
    registerDesktopAgentHandlers(mainWindow, session)
  }
}
