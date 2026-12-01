// Experimental wake barge-in: a wake detection while a reply is still playing
// cuts the reply and opens a new turn. Per-browser, like the wake-word switch;
// off by default because a reply's own echo could re-trigger the keyword.

const PREF_KEY = 'mission-control.wake-barge-in'

export function readBargeInPref(): boolean {
  try {
    return localStorage.getItem(PREF_KEY) === 'on'
  } catch {
    return false
  }
}

export function writeBargeInPref(enabled: boolean): void {
  try {
    localStorage.setItem(PREF_KEY, enabled ? 'on' : 'off')
  } catch {
    /* localStorage unavailable — the choice lasts for this page load only */
  }
}
