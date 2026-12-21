import { join } from 'path'
import { expect, it, vi } from 'vitest'

const { appendFileSync, mkdirSync } = vi.hoisted(() => ({
  appendFileSync: vi.fn(),
  mkdirSync: vi.fn()
}))

vi.mock('electron', () => ({
  app: {
    isPackaged: true,
    getAppPath: () => { throw new Error('Packaged logs must use the runtime root') },
    getPath: () => 'synthetic-user-data'
  },
  ipcMain: {}
}))

vi.mock('fs', async (importOriginal) => ({
  ...await importOriginal<typeof import('fs')>(),
  appendFileSync,
  existsSync: () => true,
  mkdirSync
}))

import { appendElectronLog } from '../src/main/handlers/logs'

it('writes packaged startup diagnostics in user data without embedding paths in the record', () => {
  appendElectronLog('ERROR', 'Required AskRex startup files are missing', {
    event: 'bridge_validation',
    missing_scripts: ['rex_setup_bridge'],
    managed_python_missing: true
  })

  const [filename, line] = appendFileSync.mock.calls[0]
  expect(filename).toBe(join('synthetic-user-data', 'data', 'logs', 'rex.log'))
  expect(line).not.toContain('synthetic-user-data')
  expect(JSON.parse(line)).toMatchObject({
    extra: {
      event: 'bridge_validation',
      missing_scripts: ['rex_setup_bridge'],
      managed_python_missing: true
    }
  })
})
