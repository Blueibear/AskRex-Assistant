import React, { useState } from 'react'
import type { AgentMonitorCandidate, DailyMonitorTime } from '../../types/ipc'
import { TIMEZONE_LIST } from './timeZones'

export function AgentMonitorSchedule({ agent, disabled, review }: {
  agent: AgentMonitorCandidate
  disabled: boolean
  review: (daily?: DailyMonitorTime) => void
}): React.ReactElement {
  const [frequency, setFrequency] = useState('hourly')
  const [time, setTime] = useState('')
  const [timeZone, setTimeZone] = useState(() => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC')
  const daily = !agent.paused && !agent.scheduleLabel && frequency === 'daily'

  return (
    <form className="space-y-2" onSubmit={event => {
      event.preventDefault()
      review(daily ? { time, timeZone: timeZone.trim() } : undefined)
    }}>
      <p>{agent.name} ({agent.scope}){agent.scheduleLabel ? ` · ${agent.scheduleLabel}` : ''}</p>
      <fieldset disabled={disabled} className="flex flex-wrap items-end gap-2">
        {!agent.paused && !agent.scheduleLabel && (
          <label className="grid gap-1">
            Frequency
            <select className="rounded border border-border bg-surface px-2 py-1"
              value={frequency} onChange={event => setFrequency(event.target.value)}>
              <option value="hourly">Hourly</option>
              <option value="daily">Daily</option>
            </select>
          </label>
        )}
        {daily && (
          <>
            <label className="grid gap-1">
              Local time
              <input type="time" required value={time} onChange={event => setTime(event.target.value)}
                className="rounded border border-border bg-surface px-2 py-1" />
            </label>
            <label className="grid gap-1">
              Time zone
              <input type="text" required maxLength={100} list="monitor-time-zones" value={timeZone}
                onChange={event => setTimeZone(event.target.value)}
                className="rounded border border-border bg-surface px-2 py-1" />
            </label>
          </>
        )}
        <button type="submit" className="rounded border border-border px-2 py-1">
          {agent.paused ? 'Review resuming monitor' : 'Review schedule'}
        </button>
      </fieldset>
    </form>
  )
}

export function MonitorTimeZones(): React.ReactElement {
  return (
    <datalist id="monitor-time-zones">
      {!TIMEZONE_LIST.includes('UTC') && <option value="UTC" />}
      {TIMEZONE_LIST.map(zone => <option key={zone} value={zone} />)}
    </datalist>
  )
}
