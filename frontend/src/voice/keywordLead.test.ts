import { describe, expect, it } from 'vitest'

import { hasKeywordLead } from './useVoiceSession'

// Cloud transcripts of wake turns from the kiosk on 2026-12-02.
describe('hasKeywordLead', () => {
  it.each([
    'Mission Control, this is directly in front of the desk.',
    "Mission control, I'm talking to you from the couch.",
    'condition control. I\'m talking to you from the couch',
    "You should control I'm talking to you from the couch with my audio book",
  ])('accepts a real attempt: %s', (text) => {
    expect(hasKeywordLead(text)).toBe(true)
  })

  it.each([
    'Good job.',
    "yn amlwg. Diolch yn fawr am wylio'r fideo.",
    "conversation he'd ever held with her.",
    'Thanks to Rick Levin.',
    'Dark Side.',
    'opportunities and arms and loyalty to make the world a better place.',
    'Turn it all down so we can finally get some control here',
  ])('rejects audiobook text: %s', (text) => {
    expect(hasKeywordLead(text)).toBe(false)
  })
})
