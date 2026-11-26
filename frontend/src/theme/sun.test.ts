import { describe, expect, it } from 'vitest'
import { isDaylight, sunTimes } from './sun'

// Published NOAA times, compared as UTC instants so the test is independent of the
// machine's zone. Tolerance: a few minutes (the equation is good to ~1 min).
const near = (actual: Date, expectedIso: string, minutes = 3) =>
  expect(Math.abs(actual.valueOf() - new Date(expectedIso).valueOf())).toBeLessThan(minutes * 60_000)

const SEATTLE = { lat: 47.6062, lon: -122.3321 }

describe('sunTimes', () => {
  it('matches Seattle at the summer solstice', () => {
    // A time on that day in any zone west of UTC+5 still resolves to 21 June locally.
    const sun = sunTimes(new Date(2026, 5, 21, 12), SEATTLE.lat, SEATTLE.lon)
    expect(sun.kind).toBe('normal')
    if (sun.kind !== 'normal') return
    near(sun.sunrise, '2026-06-21T12:11:00Z') // 05:11 PDT
    near(sun.sunset, '2026-06-22T04:11:00Z') // 21:11 PDT
  })

  it('matches Seattle at the winter solstice', () => {
    const sun = sunTimes(new Date(2026, 11, 21, 12), SEATTLE.lat, SEATTLE.lon)
    if (sun.kind !== 'normal') throw new Error('expected a normal day')
    near(sun.sunrise, '2026-12-21T15:55:00Z') // 07:55 PST
    near(sun.sunset, '2026-12-22T00:20:00Z') // 16:20 PST
  })

  it('reports polar day and polar night above the Arctic Circle', () => {
    expect(sunTimes(new Date(2026, 5, 21, 12), 78.22, 15.65).kind).toBe('polar-day') // Longyearbyen
    expect(sunTimes(new Date(2026, 11, 21, 12), 78.22, 15.65).kind).toBe('polar-night')
  })
})

describe('isDaylight', () => {
  const sunrise = new Date('2026-03-01T14:00:00Z')
  const sunset = new Date('2026-03-02T01:00:00Z')
  const day = { kind: 'normal' as const, sunrise, sunset }

  it('is light from sunrise up to (not including) sunset', () => {
    expect(isDaylight(new Date('2026-03-01T13:59:00Z'), day)).toBe(false)
    expect(isDaylight(sunrise, day)).toBe(true)
    expect(isDaylight(new Date('2026-03-02T00:59:00Z'), day)).toBe(true)
    expect(isDaylight(sunset, day)).toBe(false)
  })

  it('follows polar day and night', () => {
    expect(isDaylight(sunrise, { kind: 'polar-day' })).toBe(true)
    expect(isDaylight(sunrise, { kind: 'polar-night' })).toBe(false)
  })
})
