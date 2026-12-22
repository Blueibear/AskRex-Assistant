import React, { useEffect, useRef, useState } from 'react'
import { NavLink, useLocation, useNavigate } from 'react-router-dom'
import { useNotificationsStore } from '../store/notificationsStore'
import { useGlobalShortcuts } from '../hooks/useGlobalShortcuts'
import { HelpOverlay } from '../components/HelpOverlay'
import type { UserProfile } from '../types/ipc'
import {
  applyTurnStatusUpdate,
  createTurnStatusState,
  hasActiveTurn,
} from '../types/turnStatusState'
import brandIcon from "../assets/icon_square.png";
import brandWordmark from "../assets/Horizontal-UI-Wordmark.png";

type RexStatusValue =
  | 'starting'
  | 'idle'
  | 'wake_listening'
  | 'listening'
  | 'followup_listening'
  | 'thinking'
  | 'checking'
  | 'acting'
  | 'verifying'
  | 'executing'
  | 'processing'
  | 'speaking'
  | 'cooldown'
  | 'done'
  | 'error'
  | 'cancelled'

const STATUS_LABEL: Record<RexStatusValue, string> = {
  starting: 'Starting',
  idle: 'Idle',
  wake_listening: 'Wake Listening',
  listening: 'Listening',
  followup_listening: 'Follow-Up Listening',
  thinking: 'Thinking',
  checking: 'Checking',
  acting: 'Acting',
  verifying: 'Verifying',
  executing: 'Executing',
  processing: 'Processing',
  speaking: 'Speaking',
  cooldown: 'Resetting',
  done: 'Done',
  error: 'Error',
  cancelled: 'Cancelled'
}

const STATUS_COLOR: Record<RexStatusValue, string> = {
  starting: 'bg-accent/15 text-accent',
  idle: 'bg-surface-raised text-text-muted',
  wake_listening: 'bg-red-500/15 text-red-400',
  listening: 'bg-blue-500/15 text-blue-400',
  followup_listening: 'bg-red-500/15 text-red-400',
  thinking: 'bg-amber-500/15 text-amber-400',
  checking: 'bg-blue-500/15 text-blue-400',
  acting: 'bg-purple-500/15 text-purple-400',
  verifying: 'bg-cyan-500/15 text-cyan-400',
  executing: 'bg-purple-500/15 text-purple-400',
  processing: 'bg-amber-500/15 text-amber-400',
  speaking: 'bg-green-500/15 text-green-400',
  cooldown: 'bg-accent/15 text-accent',
  done: 'bg-green-500/15 text-green-400',
  error: 'bg-red-500/15 text-red-400',
  cancelled: 'bg-surface-raised text-text-muted'
}

function useRexStatus(): RexStatusValue {
  const [status, setStatus] = useState<RexStatusValue>('idle')
  const turnStatusRef = useRef(createTurnStatusState())

  useEffect(() => {
    let cancelled = false

    const loadStatus = (): void => {
      void window.rex
        .getStatus()
        .then((d) => {
          if (cancelled || hasActiveTurn(turnStatusRef.current)) return
          const s = d.status ?? 'idle'
          setStatus(s as RexStatusValue)
        })
        .catch(() => {
          // Keep the last known status if the bridge is not ready yet.
        })
    }

    loadStatus()
    const interval = window.setInterval(loadStatus, 1500)
    return () => {
      cancelled = true
      window.clearInterval(interval)
    }
  }, [])

  useEffect(() => {
    const cleanup = window.rex.onStatusChange?.((nextStatus) => {
      if (nextStatus && !hasActiveTurn(turnStatusRef.current)) {
        setStatus(nextStatus.trim() as RexStatusValue)
      }
    })
    return () => {
      cleanup?.()
    }
  }, [])

  useEffect(() => {
    const cleanup = window.rex.onTurnStatus?.((update) => {
      setStatus(applyTurnStatusUpdate(turnStatusRef.current, update))
    })
    return () => {
      cleanup?.()
    }
  }, [])

  return status
}

function StatusIndicator(): React.ReactElement {
  const status = useRexStatus()
  const label = STATUS_LABEL[status] ?? status
  const colorClass = STATUS_COLOR[status] ?? STATUS_COLOR.idle
  return (
    <span
      className={`text-xs font-medium px-2 py-0.5 rounded-full ${colorClass} flex-shrink-0`}
      aria-label={`Rex status: ${label}`}
    >
      {label}
    </span>
  )
}

interface AppLayoutProps {
  children: React.ReactNode
}

interface NavItem {
  path: string
  label: string
  icon: React.ReactElement
  showUnread?: boolean
}

function useIsNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => window.innerWidth < 900)
  useEffect(() => {
    const handler = (): void => setNarrow(window.innerWidth < 900)
    window.addEventListener('resize', handler)
    return () => window.removeEventListener('resize', handler)
  }, [])
  return narrow
}

const navItems: NavItem[] = [
  {
    path: '/home',
    label: 'Home',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <path
          d="M2 8L9 2l7 6v8a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V8z"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
        <path d="M6 17v-6h6v6" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      </svg>
    )
  },
  {
    path: '/chat',
    label: 'Chat',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <path
          d="M3 3h12a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H6l-3 3V4a1 1 0 0 1 1-1z"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
      </svg>
    )
  },
  {
    path: '/voice',
    label: 'Voice',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="7" y="2" width="4" height="8" rx="2" stroke="currentColor" strokeWidth="1.4" />
        <path
          d="M4 9a5 5 0 0 0 10 0"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
        />
        <line x1="9" y1="14" x2="9" y2="16" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/tasks',
    label: 'Tasks',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="2" y="2" width="14" height="14" rx="2" stroke="currentColor" strokeWidth="1.4" />
        <path d="M5 9l3 3 5-5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    )
  },
  {
    path: '/calendar',
    label: 'Calendar',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="2" y="4" width="14" height="12" rx="1.5" stroke="currentColor" strokeWidth="1.4" />
        <path d="M6 2v4M12 2v4M2 8h14" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/reminders',
    label: 'Reminders',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <path
          d="M9 2a6 6 0 0 1 6 6v3l1 2H2l1-2V8a6 6 0 0 1 6-6z"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
        <path d="M7 15a2 2 0 0 0 4 0" stroke="currentColor" strokeWidth="1.4" />
      </svg>
    )
  },
  {
    path: '/memories',
    label: 'Memories',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <circle cx="9" cy="9" r="7" stroke="currentColor" strokeWidth="1.4" />
        <circle cx="9" cy="9" r="3" stroke="currentColor" strokeWidth="1.4" />
      </svg>
    )
  },
  {
    path: '/email',
    label: 'Email',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="2" y="4" width="14" height="10" rx="1.5" stroke="currentColor" strokeWidth="1.4" />
        <path d="M2 6l7 5 7-5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/notifications',
    label: 'Notifications',
    showUnread: true,
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <circle cx="9" cy="3" r="1.5" fill="currentColor" />
        <path d="M5 7h8M4 11h10M6 15h6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/shopping',
    label: 'Shopping List',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <path
          d="M3 2h1.5l2 8h7l1.5-6H5.5"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <circle cx="7.5" cy="14" r="1.2" fill="currentColor" />
        <circle cx="12.5" cy="14" r="1.2" fill="currentColor" />
      </svg>
    )
  },
  {
    path: '/logs',
    label: 'Logs',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="2" y="2" width="14" height="14" rx="1.5" stroke="currentColor" strokeWidth="1.4" />
        <path d="M5 6h8M5 9h6M5 12h4" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/usage',
    label: 'Usage',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="2" y="10" width="3" height="6" rx="0.5" stroke="currentColor" strokeWidth="1.4" />
        <rect x="7" y="6" width="3" height="10" rx="0.5" stroke="currentColor" strokeWidth="1.4" />
        <rect x="12" y="2" width="3" height="14" rx="0.5" stroke="currentColor" strokeWidth="1.4" />
      </svg>
    )
  },
  {
    path: '/home-assistant',
    label: 'Home Assistant',
    icon: (
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
        <polyline points="9 22 9 12 15 12 15 22" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      </svg>
    )
  },
  {
    path: '/integrations',
    label: 'Integrations',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <circle cx="4" cy="9" r="2.5" stroke="currentColor" strokeWidth="1.4" />
        <circle cx="14" cy="4" r="2.5" stroke="currentColor" strokeWidth="1.4" />
        <circle cx="14" cy="14" r="2.5" stroke="currentColor" strokeWidth="1.4" />
        <path d="M6.5 8L11.5 5M6.5 10L11.5 13" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/pairing',
    label: 'Mobile Pairing',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <rect x="5" y="2" width="8" height="14" rx="2" stroke="currentColor" strokeWidth="1.4" />
        <path d="M7.5 5h3M8 13h2" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      </svg>
    )
  },
  {
    path: '/about',
    label: 'About',
    icon: (
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <circle cx="9" cy="9" r="7" stroke="currentColor" strokeWidth="1.4" />
        <path d="M9 8v5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
        <circle cx="9" cy="5.5" r="0.8" fill="currentColor" />
      </svg>
    )
  }
]

/** Map each route path to the human-readable section name shown in the topbar */
const sectionNames: Record<string, string> = {
  '/home': 'Home',
  '/chat': 'Chat',
  '/voice': 'Voice',
  '/tasks': 'Tasks',
  '/calendar': 'Calendar',
  '/reminders': 'Reminders',
  '/memories': 'Memories',
  '/email': 'Email',
  '/sms': 'SMS',
  '/notifications': 'Notifications',
  '/shopping': 'Shopping List',
  '/logs': 'Logs',
  '/history': 'History',
  '/usage': 'Usage',
  '/integrations': 'Integrations',
  '/pairing': 'Mobile Pairing',
  '/profile': 'Profile',
  '/settings': 'Settings',
  '/home/devices': 'Devices',
  '/home-assistant': 'Home Assistant',
  '/settings/home-assistant': 'Home Assistant Settings',
  '/quick-actions': 'Quick Actions',
  '/about': 'About'
}

export function AppLayout({ children }: AppLayoutProps): React.ReactElement {
  const narrow = useIsNarrow()
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const unreadCount = useNotificationsStore((state) => state.unreadCount)
  const fetchUnreadCount = useNotificationsStore((state) => state.fetchUnreadCount)
  const { isHelpOpen, closeHelp } = useGlobalShortcuts()

  // Poll unread notification count every 30 seconds.
  useEffect(() => {
    void fetchUnreadCount()
    const id = setInterval(() => void fetchUnreadCount(), 30_000)
    return () => clearInterval(id)
  }, [fetchUnreadCount])

  const sectionName = sectionNames[pathname] ?? 'Rex'
  const [sidebarProfile, setSidebarProfile] = useState<UserProfile | null>(null)

  useEffect(
    () => window.rex.onOpenVoiceSettings(() => {
      navigate('/settings?section=voice', { replace: pathname === '/settings' })
    }),
    [navigate, pathname],
  )

  useEffect(() => {
    let cancelled = false
    void window.rex.getProfile().then((result) => {
      if (!cancelled && result.ok && result.profile) setSidebarProfile(result.profile)
    }).catch(() => undefined)
    return () => { cancelled = true }
  }, [])

  return (
    <div className="flex h-screen bg-bg text-text-primary overflow-hidden">
      {isHelpOpen && <HelpOverlay onClose={closeHelp} />}
      {/* Sidebar */}
      <aside
        className="flex flex-col flex-shrink-0 bg-surface border-r border-border transition-all duration-200"
        style={{ width: narrow ? 64 : 240 }}
      >
        {/* Logo / wordmark */}
        <div className="flex items-center px-4 py-4 border-b border-border">
          {narrow ? (
            <img
              src={brandIcon}
              alt="AskRex Assistant"
              className="w-10 h-10 object-contain"
            />
          ) : (
            <div className="relative h-10 w-full max-w-[208px] overflow-hidden">
              <img
                src={brandWordmark}
                alt="AskRex"
                className="absolute left-1/2 top-1/2 w-[280px] max-w-none -translate-x-1/2 -translate-y-1/2 object-contain"
              />
            </div>
          )}
        </div>

        {/* Nav items */}
        <nav className="flex-1 overflow-y-auto py-2" aria-label="Main navigation">
          {navItems.map((item) => (
            <NavLink
              key={item.path}
              to={item.path}
              className={({ isActive }) =>
                [
                  'flex items-center gap-3 px-4 py-2.5 mx-2 rounded-lg text-sm transition-colors',
                  'motion-safe:transition-transform motion-safe:duration-100 motion-safe:hover:scale-[1.02]',
                  isActive
                    ? 'bg-accent/15 text-accent font-medium'
                    : 'text-text-secondary hover:bg-surface-raised hover:text-text-primary'
                ].join(' ')
              }
              title={narrow ? item.label : undefined}
            >
              {/* Icon with optional unread dot when collapsed */}
              <span className="relative flex-shrink-0">
                {item.icon}
                {item.showUnread && narrow && unreadCount > 0 && (
                  <span className="absolute -top-1 -right-1 w-2 h-2 rounded-full bg-accent" aria-hidden="true" />
                )}
              </span>

              {!narrow && (
                <>
                  <span className="flex-1">{item.label}</span>

                  {/* Unread count badge for Notifications */}
                  {item.showUnread && unreadCount > 0 && (
                    <span className="min-w-[18px] h-[18px] flex items-center justify-center rounded-full bg-accent text-white text-[10px] font-bold px-1 leading-none">
                      {unreadCount > 99 ? '99+' : unreadCount}
                    </span>
                  )}
                </>
              )}
            </NavLink>
          ))}
        </nav>

        {/* Bottom: user profile + settings shortcut */}
        <div className="flex items-center gap-3 px-4 py-4 border-t border-border">
          <button
            type="button"
            onClick={() => navigate('/profile')}
            className="flex-shrink-0 w-8 h-8 rounded-full bg-surface-raised hover:bg-surface-raised/80 flex items-center justify-center text-text-secondary hover:text-text-primary text-sm font-medium overflow-hidden transition-colors"
            aria-label="Open user profile"
            title={narrow ? 'Profile' : undefined}
          >
            {sidebarProfile?.avatar_data && sidebarProfile.avatar_mime_type ? (
              <img
                src={`data:${sidebarProfile.avatar_mime_type};base64,${sidebarProfile.avatar_data}`}
                alt="Current user avatar"
                className="w-full h-full object-cover"
              />
            ) : (
              <span aria-hidden="true">{sidebarProfile?.initials ?? 'U'}</span>
            )}
          </button>
          {!narrow && (
            <button
              type="button"
              onClick={() => navigate('/settings')}
              className="flex items-center gap-2 text-text-secondary hover:text-text-primary text-sm transition-colors"
              aria-label="Settings"
            >
              <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <path
                  d="M6.5 1.5h3l.5 1.5a5 5 0 0 1 1.2.7l1.5-.5 1.5 2.6-1.2 1a5 5 0 0 1 0 1.4l1.2 1-1.5 2.6-1.5-.5A5 5 0 0 1 10 12.3l-.5 1.5h-3L6 12.3a5 5 0 0 1-1.2-.7L3.3 12 1.8 9.4l1.2-1a5 5 0 0 1 0-1.4l-1.2-1L3.3 3.4l1.5.5A5 5 0 0 1 6 3.2L6.5 1.5z"
                  stroke="currentColor"
                  strokeWidth="1.2"
                  strokeLinejoin="round"
                />
                <circle cx="8" cy="8" r="2" stroke="currentColor" strokeWidth="1.2" />
              </svg>
              Settings
            </button>
          )}
        </div>
      </aside>

      {/* Main content */}
      <div className="flex flex-col flex-1 overflow-hidden">
        {/* Topbar */}
        <header className="flex items-center justify-between h-14 px-6 border-b border-border bg-surface flex-shrink-0">
          <h1 className="text-text-primary font-semibold text-base">{sectionName}</h1>
          <StatusIndicator />
        </header>

        {/* Scrollable content area */}
        <main className="flex-1 overflow-y-auto">{children}</main>
      </div>
    </div>
  )
}
