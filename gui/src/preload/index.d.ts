import type { RexAPI } from '../types/ipc'

declare global {
  interface Window {
    rex: RexAPI
  }
}
