// Sunrise / sunset for a day at a place — a pure function, no network (same class as
// dates.ts and holidays.ts). The standard "sunrise equation" (NOAA / suncalc lineage),
// accurate to about a minute at household latitudes, which is all a theme switch needs.
// See docs/dark-mode.md.

const RAD = Math.PI / 180
const DAY_MS = 86_400_000
const J1970 = 2_440_588
const J2000 = 2_451_545
const J0 = 0.0009
// Sun's apparent radius plus atmospheric refraction: the disc's upper edge on the horizon.
const HORIZON = -0.833 * RAD
const OBLIQUITY = 23.4397 * RAD

const toJulian = (date: Date) => date.valueOf() / DAY_MS - 0.5 + J1970
const fromJulian = (julian: number) => new Date((julian + 0.5 - J1970) * DAY_MS)

export type SunTimes =
  | { kind: 'normal'; sunrise: Date; sunset: Date }
  // Polar day / night: the sun never crosses the horizon that day.
  | { kind: 'polar-day' }
  | { kind: 'polar-night' }

/** Sunrise and sunset on the local calendar day containing `day` (any time that day). */
export function sunTimes(day: Date, latitude: number, longitude: number): SunTimes {
  // Anchor on local noon so the solar cycle found is this calendar day's, not a neighbour's.
  const noon = new Date(day.getFullYear(), day.getMonth(), day.getDate(), 12)
  const lw = -longitude * RAD
  const phi = latitude * RAD
  const cycle = Math.round(toJulian(noon) - J2000 - J0 - lw / (2 * Math.PI))
  const transitApprox = J0 + lw / (2 * Math.PI) + cycle
  const meanAnomaly = RAD * (357.5291 + 0.98560028 * transitApprox)
  const center = RAD * (1.9148 * Math.sin(meanAnomaly) + 0.02 * Math.sin(2 * meanAnomaly) + 0.0003 * Math.sin(3 * meanAnomaly))
  const eclipticLongitude = meanAnomaly + center + RAD * 102.9372 + Math.PI
  const declination = Math.asin(Math.sin(OBLIQUITY) * Math.sin(eclipticLongitude))
  const equationOfTime = 0.0053 * Math.sin(meanAnomaly) - 0.0069 * Math.sin(2 * eclipticLongitude)
  const solarNoon = J2000 + transitApprox + equationOfTime

  const cosHourAngle = (Math.sin(HORIZON) - Math.sin(phi) * Math.sin(declination)) / (Math.cos(phi) * Math.cos(declination))
  if (cosHourAngle > 1) return { kind: 'polar-night' }
  if (cosHourAngle < -1) return { kind: 'polar-day' }
  const hourAngle = Math.acos(cosHourAngle)
  const set = J2000 + J0 + (hourAngle + lw) / (2 * Math.PI) + cycle + equationOfTime
  return { kind: 'normal', sunrise: fromJulian(solarNoon - (set - solarNoon)), sunset: fromJulian(set) }
}

/** Is it daytime (between sunrise and sunset) at `now`? */
export function isDaylight(now: Date, sun: SunTimes): boolean {
  if (sun.kind === 'polar-day') return true
  if (sun.kind === 'polar-night') return false
  return now >= sun.sunrise && now < sun.sunset
}
