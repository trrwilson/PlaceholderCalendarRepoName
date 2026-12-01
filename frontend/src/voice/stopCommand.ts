// "Mission Control, stop" — a turn whose whole command is a stop word ends with
// no reply and no feedback. Anchored on purpose: "stop the timer" is a real
// request for the assistant and must not match.

const STOP_RE =
  /^(?:stop|stop it|stop talking|cancel|never\s*mind|quiet|be quiet|shush|hush|enough|that'?s enough|forget it|shut up)[\s.!,]*$/i

/** True when `command` — a final user transcript with the wake phrase already
 *  stripped — is only a stop word. */
export function isStopCommand(command: string): boolean {
  return STOP_RE.test(command.trim())
}
