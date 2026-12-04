import type { LiveServerMessage } from '@google/genai'
import { describe, expect, it } from 'vitest'

import { GeminiVoiceProvider } from './gemini'
import type { VoiceEvent } from './types'

const grant = { provider: 'gemini', token: 't', model: 'gemini-4-live', expires_at: '' }

function setup() {
  const events: VoiceEvent[] = []
  const provider = new GeminiVoiceProvider(grant as never, (e) => events.push(e))
  // `handle` is the SDK's `onmessage`; drive it directly with recorded shapes.
  const send = (message: Record<string, unknown>) =>
    (provider as unknown as { handle(m: LiveServerMessage): void }).handle(message as unknown as LiveServerMessage)
  const kinds = () => events.map((e) => e.type)
  return { send, kinds }
}

const audio = { serverContent: { modelTurn: { parts: [{ inlineData: { data: 'AAAA', mimeType: 'audio/pcm' } }] } } }
const call = { toolCall: { functionCalls: [{ id: 'c1', name: 'cancel_timer', args: {} }] } }

describe('GeminiVoiceProvider completion', () => {
  it('holds completion for a calls-only turn and completes on the answer turn (Gemini 4 Live)', () => {
    const { send, kinds } = setup()
    send(call)
    send({ serverContent: { generationComplete: true } })
    send({ serverContent: { turnComplete: true } })
    expect(kinds()).toEqual(['tool-call'])

    send(audio)
    send({ serverContent: { generationComplete: true } })
    send({ serverContent: { turnComplete: true } })
    expect(kinds()).toEqual(['tool-call', 'audio', 'generation-complete', 'turn-complete'])
  })

  it('is order-safe when generationComplete arrives before the tool call', () => {
    const { send, kinds } = setup()
    send({ serverContent: { generationComplete: true } })
    send(call)
    send({ serverContent: { turnComplete: true } })
    expect(kinds()).toEqual(['tool-call'])
  })

  it('passes a single call-then-answer turn through unchanged (3.x)', () => {
    const { send, kinds } = setup()
    send(call)
    send(audio)
    send({ serverContent: { generationComplete: true } })
    send({ serverContent: { turnComplete: true } })
    expect(kinds()).toEqual(['tool-call', 'audio', 'generation-complete', 'turn-complete'])
  })

  it('completes a silent answer turn after a display-only tool round', () => {
    const { send, kinds } = setup()
    send(call)
    send({ serverContent: { turnComplete: true } })
    send({ serverContent: { generationComplete: true } })
    send({ serverContent: { turnComplete: true } })
    expect(kinds()).toEqual(['tool-call', 'generation-complete', 'turn-complete'])
  })
})
