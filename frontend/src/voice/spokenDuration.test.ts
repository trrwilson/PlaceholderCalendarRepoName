import { describe, expect, it } from 'vitest'
import { spokenDurationSeconds } from './spokenDuration'

describe('spokenDurationSeconds', () => {
  it.each([
    ['Mission Control, set a timer for three minutes.', 180],
    ['set a timer for four and a half minutes', 270],
    ['two and a half minutes', 150],
    ['a timer for 45 minutes', 2700],
    ['twenty-five minutes', 1500],
    ['ninety seconds', 90],
    ['an hour and a half', 5400],
    ['half an hour', 1800],
    ['a minute and a half', 90],
    ['one hour and twenty minutes', 4800],
    ['1 hour 30 minutes', 5400],
    ['1.5 minutes', 90],
  ])('%s → %i s', (text, seconds) => {
    expect(spokenDurationSeconds(text)).toBe(seconds)
  })

  it.each([
    ['set a timer', null],
    ['set a timer for 5 pm', null],
    ['three minutes, no, four minutes', null],
  ])('%s → null', (text, expected) => {
    expect(spokenDurationSeconds(text)).toBe(expected)
  })
})
