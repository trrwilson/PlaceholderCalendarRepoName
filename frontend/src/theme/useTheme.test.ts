import { renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { fallbackSunTimes, readThemePreference, resolveTheme, THEME_KEY, useTheme } from './useTheme'

afterEach(() => {
  window.localStorage.clear()
  vi.unstubAllGlobals()
  delete document.documentElement.dataset.theme
})

const DAY = { kind: 'normal' as const, sunrise: new Date(2026, 2, 1, 6, 30), sunset: new Date(2026, 2, 1, 18, 0) }

describe('resolveTheme', () => {
  it('honours a fixed preference regardless of the hour', () => {
    expect(resolveTheme('dark', new Date(2026, 2, 1, 12), DAY)).toBe('dark')
    expect(resolveTheme('light', new Date(2026, 2, 1, 23), DAY)).toBe('light')
  })

  it('follows sunrise and sunset in sun mode', () => {
    expect(resolveTheme('sun', new Date(2026, 2, 1, 6, 29), DAY)).toBe('dark')
    expect(resolveTheme('sun', new Date(2026, 2, 1, 6, 30), DAY)).toBe('light')
    expect(resolveTheme('sun', new Date(2026, 2, 1, 18, 0), DAY)).toBe('dark')
  })
})

describe('readThemePreference', () => {
  it('defaults to light and ignores junk', () => {
    expect(readThemePreference()).toBe('light')
    window.localStorage.setItem(THEME_KEY, 'neon')
    expect(readThemePreference()).toBe('light')
    window.localStorage.setItem(THEME_KEY, 'sun')
    expect(readThemePreference()).toBe('sun')
  })
})

describe('useTheme', () => {
  it('uses fixed fallback hours until a location is known', () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ latitude: null, longitude: null })))))
    window.localStorage.setItem(THEME_KEY, 'sun')
    const night = new Date(2026, 2, 1, 21)
    const { result } = renderHook(() => useTheme('', night))
    expect(result.current.sun).toEqual(fallbackSunTimes(night))
    expect(result.current.locationKnown).toBe(false)
    expect(result.current.theme).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })

  it('switches to real sun times once the household location loads', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ latitude: 47.6, longitude: -122.3 })))))
    window.localStorage.setItem(THEME_KEY, 'sun')
    const { result } = renderHook(() => useTheme('', new Date(2026, 5, 21, 12)))
    await waitFor(() => expect(result.current.locationKnown).toBe(true))
    expect(result.current.sun.kind).toBe('normal')
    expect(result.current.sun).not.toEqual(fallbackSunTimes(new Date(2026, 5, 21, 12)))
  })
})
