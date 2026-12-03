// Deterministic reading of a spoken timer duration ("three and a half minutes",
// "an hour and twenty minutes", "90 seconds") from the user's transcript.
//
// Speech-to-speech models build `start_timer` arguments from the audio
// directly, and have been seen to disagree with the separate transcript of the
// same turn ("three minutes" → 3.5 min, "four and a half minutes" → 45 min).
// Durations are a closed grammar, so `start_timer` cross-checks the model's
// number against this parse and trusts the words when the two disagree.

const ONES: Record<string, number> = {
  zero: 0, one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8,
  nine: 9, ten: 10, eleven: 11, twelve: 12, thirteen: 13, fourteen: 14, fifteen: 15,
  sixteen: 16, seventeen: 17, eighteen: 18, nineteen: 19,
}
const TENS: Record<string, number> = {
  twenty: 20, thirty: 30, forty: 40, fifty: 50, sixty: 60, seventy: 70, eighty: 80, ninety: 90,
}
const UNIT_SECONDS: Record<string, number> = {
  second: 1, seconds: 1, sec: 1, secs: 1,
  minute: 60, minutes: 60, min: 60, mins: 60,
  hour: 3600, hours: 3600, hr: 3600, hrs: 3600,
}

/** `[value, nextIndex]` for a number at `i` (digits or words), else null. */
function readNumber(t: string[], i: number): [number, number] | null {
  const tok = t[i]
  if (tok === undefined) return null
  if (/^\d+(\.\d+)?$/.test(tok)) return [Number(tok), i + 1]
  if (tok in TENS) {
    const next = t[i + 1]
    if (next !== undefined && next in ONES && ONES[next] > 0 && ONES[next] < 10) {
      return [TENS[tok] + ONES[next], i + 2]
    }
    return [TENS[tok], i + 1]
  }
  if (tok in ONES) return [ONES[tok], i + 1]
  return null
}

function isAndAHalf(t: string[], i: number): boolean {
  return t[i] === 'and' && (t[i + 1] === 'a' || t[i + 1] === 'an') && t[i + 2] === 'half'
}

/** One `<quantity> <unit>` component starting at `i`: `[seconds, nextIndex]`. */
function readComponent(t: string[], i: number): [number, number] | null {
  let value: number
  let j: number
  let half = false
  if (t[i] === 'half' && (t[i + 1] === 'a' || t[i + 1] === 'an')) {
    value = 0.5
    j = i + 2
    half = true
  } else if (t[i] === 'a' || t[i] === 'an') {
    value = 1
    j = i + 1
  } else {
    const n = readNumber(t, i)
    if (!n) return null
    ;[value, j] = n
  }
  if (!half && isAndAHalf(t, j)) {
    value += 0.5
    j += 3
    half = true
  }
  const unit = UNIT_SECONDS[t[j]]
  if (unit === undefined) return null
  j += 1
  if (!half && isAndAHalf(t, j)) {
    value += 0.5
    j += 3
  }
  return [value * unit, j]
}

/**
 * Total seconds of the one duration spoken in `text`, or null when there is
 * none or more than one (a self-correction like "three — no, four minutes" is
 * left to the model rather than guessed at).
 */
export function spokenDurationSeconds(text: string): number | null {
  const t = text
    .toLowerCase()
    .replace(/(\d),(\d)/g, '$1$2')
    .replace(/[^a-z0-9.\s-]/g, ' ')
    .replace(/-/g, ' ')
    .split(/\s+/)
    .map((w) => w.replace(/\.$/, ''))
    .filter(Boolean)
  let total: number | null = null
  let groupEnd = -1
  for (let i = 0; i < t.length; ) {
    const c = readComponent(t, i)
    if (!c) {
      i += 1
      continue
    }
    const [seconds, next] = c
    // Components join into one duration only when adjacent or "and"-linked:
    // "1 hour 30 minutes", "an hour and twenty minutes".
    const continues = total !== null && (i === groupEnd || (t[groupEnd] === 'and' && i === groupEnd + 1))
    if (total !== null && !continues) return null
    total = (total ?? 0) + seconds
    groupEnd = next
    i = next
  }
  return total === null ? null : Math.round(total)
}
