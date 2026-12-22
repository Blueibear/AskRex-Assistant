export const SETTINGS_CATEGORY_IDS = [
  'general',
  'voice',
  'ai',
  'integrations',
  'notifications',
  'privacy',
  'users',
  'audio',
  'system',
  'about'
] as const

export type SettingsCategoryId = (typeof SETTINGS_CATEGORY_IDS)[number]

export function settingsCategoryFromSearch(search: URLSearchParams): SettingsCategoryId {
  const requested = search.get('section')
  return SETTINGS_CATEGORY_IDS.find((category) => category === requested) ?? 'general'
}
