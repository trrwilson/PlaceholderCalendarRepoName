import { describe, expect, it } from 'vitest'

import { isStopCommand } from './stopCommand'

describe('isStopCommand', () => {
  it.each(['stop', 'Stop.', 'stop!', 'Cancel', 'never mind', 'Nevermind.', 'be quiet', "that's enough", 'stop talking'])(
    'matches %j',
    (text) => expect(isStopCommand(text)).toBe(true),
  )

  it.each(['stop the timer', 'cancel the timer', 'stop the music please', "what's on today", ''])(
    'leaves real requests alone: %j',
    (text) => expect(isStopCommand(text)).toBe(false),
  )
})
