import { useEffect, useMemo, useState } from 'react'
import { isDaylight, sunTimes, type SunTimes } from './sun'

// Light / dark theme. Viewer presentation, not household state: stored per-browser in
// localStorage like the colour-mode and week-start prefs. "sun" follows real local
// sunrise/sunset at the household's configured coordinates (GET /api/location); with
// none configured it falls back to fixed 7:00 / 19:00 and says so in Settings.
// The resolved theme lands on <html data-theme>, which swaps App.css's colour tokens.

export type ThemePreference = 'light' | 'dark' | 'sun'
export type Theme = 'light' | 'dark'
export type HouseholdLocation = { latitude: number | null; longitude: number | null }

export const THEME_KEY = 'mission-control.theme'
// The last applied theme, read by the pre-paint script in index.html.
const RESOLVED_KEY = 'mission-control.theme-resolved'
const FALLBACK_SUNRISE_HOUR = 7
const FALLBACK_SUNSET_HOUR = 19

export function readThemePreference(): ThemePreference {
  try {
    const stored = window.localStorage.getItem(THEME_KEY)
    return stored === 'dark' || stored === 'sun' ? stored : 'light'
  } catch {
    return 'light'
  }
}

export function fallbackSunTimes(day: Date): SunTimes {
  const at = (hour: number) => new Date(day.getFullYear(), day.getMonth(), day.getDate(), hour)
  return { kind: 'normal', sunrise: at(FALLBACK_SUNRISE_HOUR), sunset: at(FALLBACK_SUNSET_HOUR) }
}

export function resolveTheme(preference: ThemePreference, now: Date, sun: SunTimes): Theme {
  if (preference !== 'sun') return preference
  return isDaylight(now, sun) ? 'light' : 'dark'
}

export function useTheme(apiBaseUrl: string, now: Date) {
  const [preference, setPreference] = useState<ThemePreference>(readThemePreference)
  const [location, setLocation] = useState<HouseholdLocation | null>(null)

  useEffect(() => {
    try { window.localStorage.setItem(THEME_KEY, preference) } catch { /* private mode */ }
  }, [preference])

  // Coordinates are static config; one read is enough. Failure (offline, old backend)
  // just leaves the fallback hours in place — never an error on the wall.
  useEffect(() => {
    let cancelled = false
    fetch(`${apiBaseUrl}/api/location`)
      .then((response) => (response.ok ? response.json() as Promise<HouseholdLocation> : null))
      .then((body) => { if (!cancelled && body) setLocation(body) })
      .catch(() => undefined)
    return () => { cancelled = true }
  }, [apiBaseUrl])

  const locationKnown = location?.latitude != null && location.longitude != null
  const dayKey = now.toDateString()
  const sun = useMemo(
    () => (locationKnown ? sunTimes(now, location!.latitude!, location!.longitude!) : fallbackSunTimes(now)),
    // Recompute once per calendar day, not every clock tick.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [dayKey, locationKnown, location?.latitude, location?.longitude],
  )
  const theme = resolveTheme(preference, now, sun)

  useEffect(() => {
    document.documentElement.dataset.theme = theme
    try { window.localStorage.setItem(RESOLVED_KEY, theme) } catch { /* private mode */ }
  }, [theme])

  return { preference, setPreference, theme, sun, locationKnown }
}
