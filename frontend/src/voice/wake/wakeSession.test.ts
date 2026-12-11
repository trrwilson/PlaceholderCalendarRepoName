// The application-level wake/voice state machine, mic and model mocked out —
// the deterministic tests the wake-word plan asks for (its "Testing" section).
// The real detector (ONNX + microphone) is exercised separately on hardware.

import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { floatToPcm16Base64 } from '../pcm'
import type { VoiceEvent } from '../providers/types'
import { useVoiceSession } from '../useVoiceSession'

const h = vi.hoisted(() => {
  class VoiceUnavailableError extends Error {}
  class VoiceSessionError extends Error {
    kind: string
    constructor(kind: string, message: string) {
      super(message)
      this.kind = kind
    }
  }
  const detector = {
    started: false,
    suspended: false,
    disposed: false,
    running: false,
    startBehavior: (() => Promise.resolve()) as () => Promise<void>,
    onWake: (() => {}) as (event: { score: number; at: number; candidateId?: string }) => void,
    retained: [] as string[],
    endActivationCalls: 0,
    controls: [] as string[],
  }
  return {
    VoiceUnavailableError,
    VoiceSessionError,
    detector,
    setEchoCancellation: vi.fn(),
    fireWake: (score = 0.8) => detector.onWake({ score, at: performance.now() }),
    session: {
      connect: vi.fn(() => Promise.resolve()),
      startActivity: vi.fn(),
      endActivity: vi.fn(),
      sendAudio: vi.fn(),
      close: vi.fn(),
      respondTool: vi.fn(),
      surface: null as string | null,
    },
    // The active turn's mic-level callback, so a test can feed content speech.
    level: (() => {}) as (rms: number) => void,
    // The "I'm listening" cue — suppressed for wake turns, kept for push-to-talk.
    playTestTone: vi.fn(),
    emit: (() => {}) as (event: VoiceEvent) => void,
  }
})

vi.mock('../providers', () => ({
  VoiceUnavailableError: h.VoiceUnavailableError,
  VoiceSessionError: h.VoiceSessionError,
  createVoiceProvider: async (
    _url: string,
    onEvent: (event: VoiceEvent) => void,
    surface: string | null,
  ) => {
    h.emit = onEvent
    h.session.surface = surface
    return {
      timeline: { mark: vi.fn() },
      inputSampleRate: 16_000,
      outputSampleRate: 24_000,
      endpointing: 'hybrid',
      connect: h.session.connect,
      startActivity: h.session.startActivity,
      endActivity: h.session.endActivity,
      sendAudio: h.session.sendAudio,
      respondTool: h.session.respondTool,
      close: h.session.close,
    }
  },
}))

vi.mock('../audio', () => ({
  micSource: { setEchoCancellation: h.setEchoCancellation, onDiagnostic: () => () => {} },
  MicCapture: class {
    activate = vi.fn()
    start = (_chunk: (b: string) => void, onLevel?: (rms: number) => void) => {
      if (onLevel) h.level = onLevel
      return Promise.resolve()
    }
    stop = vi.fn()
  },
  AudioSink: class {
    activate = vi.fn()
    setOutputSampleRate = vi.fn()
    state = vi.fn(() => 'running')
    pending = vi.fn(() => false)
    playTestTone = h.playTestTone
    enqueue = vi.fn(() => true)
    finalizeStream = vi.fn()
    arrivalStats = vi.fn(() => ({}))
    flush = vi.fn()
    close = vi.fn()
  },
}))

vi.mock('../instrument', () => ({
  prewarmVoice: () => Promise.resolve(),
  recordVoiceTurn: vi.fn(),
  MainThreadLagProbe: class {
    start = vi.fn()
    stop = vi.fn()
    summary = vi.fn(() => ({ maxLagMs: 0, meanLagMs: 0, samples: 0 }))
  },
  VoiceTimeline: class {
    mark = vi.fn()
    elapsed = vi.fn(() => 0)
    summary = vi.fn(() => '')
    toReport = vi.fn(() => ({ milestones: {} }))
    entries = []
  },
}))

vi.mock('./detector', async () => {
  const actual = await vi.importActual<typeof import('./detector')>('./detector')
  return {
    ...actual,
    createWakeDetector: () => ({
      get running() {
        return h.detector.running
      },
      get suspended() {
        return h.detector.suspended
      },
      start: (handlers: { onWake: () => void }) => {
        h.detector.onWake = handlers.onWake
        return h.detector.startBehavior().then(() => {
          h.detector.started = true
          h.detector.running = true
        })
      },
      suspend: () => {
        h.detector.suspended = true
      },
      resume: () => {
        h.detector.suspended = false
      },
      takeRetainedAudio: () => h.detector.retained.splice(0),
      endActivation: () => {
        h.detector.endActivationCalls += 1
      },
      sendControl: (cmd: string) => {
        h.detector.controls.push(cmd)
      },
      dispose: () => {
        h.detector.disposed = true
        h.detector.running = false
      },
    }),
  }
})

const WAKE_CONFIG = {
  enabled: true,
  phrase: 'Mission Control',
  threshold: 0.5,
  cooldown_ms: 2_000,
  provider: 'openwakeword',
  providers: [
    { id: 'openwakeword', label: 'openWakeWord (in-browser)', implemented: true, configured: true },
    { id: 'azure', label: 'Azure custom keyword (backend)', implemented: true, configured: false },
  ],
  model_path: '/models/wake/mission_control.onnx',
  models_base_url: '/models/wake',
  invoke_gate_configured: false,
  invoke_gate_enabled: false,
}

const actions = {
  showView: vi.fn(),
  focusDate: vi.fn(),
  highlightEvent: vi.fn(() => ({ matched: false })),
  setPeopleFilter: vi.fn(() => ({ matched: [], unmatched: [] })),
  requestPrivacyUnlock: vi.fn(),
}
const options = { apiBaseUrl: 'http://api.test', actions }

function stubWakeConfig(body: unknown = WAKE_CONFIG, ok = true) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok, json: async () => body })) as unknown as typeof fetch,
  )
}

async function renderArmed() {
  const hook = renderHook(() => useVoiceSession(options))
  await waitFor(() => expect(h.detector.started).toBe(true))
  await waitFor(() => expect(hook.result.current.status).toBe('armed'))
  return hook
}

beforeEach(() => {
  h.detector.started = false
  h.detector.suspended = false
  h.detector.disposed = false
  h.detector.running = false
  h.detector.startBehavior = () => Promise.resolve()
  h.detector.retained = []
  h.detector.endActivationCalls = 0
  h.detector.controls = []
  h.level = () => {}
  h.session.surface = null
  h.session.connect.mockClear()
  h.session.startActivity.mockClear()
  h.session.endActivity.mockClear()
  h.session.sendAudio.mockClear()
  h.session.close.mockClear()
  vi.clearAllMocks()
  try {
    localStorage.clear()
  } catch {
    // no-op
  }
  stubWakeConfig()
})

afterEach(() => vi.unstubAllGlobals())

describe('wake-word / voice state machine', () => {
  it('arms once the detector has loaded (idle → armed)', async () => {
    const { result } = await renderArmed()
    expect(result.current.wake.state).toBe('armed')
    expect(result.current.wake.available).toBe(true)
  })

  it('a detection transitions armed → connecting → listening on the existing session path', async () => {
    const { result } = await renderArmed()

    await act(async () => {
      h.fireWake()
    })
    // Immediate acknowledgement — no waiting on the token or Gemini.
    // (connect resolves synchronously in the mock, so we land on listening.)
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.session.connect).toHaveBeenCalledTimes(1)
    expect(h.session.startActivity).toHaveBeenCalledTimes(1)
  })

  it('flushes the retained pre-roll audio into the session before the live mic', async () => {
    h.detector.retained = ['chunk-a', 'chunk-b']
    const { result } = await renderArmed()

    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.session.sendAudio).toHaveBeenCalledWith('chunk-a')
    expect(h.session.sendAudio).toHaveBeenCalledWith('chunk-b')
  })

  it('returns to armed after the turn completes', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'turn-complete' }))
    await waitFor(() => expect(result.current.status).toBe('armed'))
  })

  it('suspends the detector during a turn and resumes it after', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.detector.suspended).toBe(true)

    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'turn-complete' }))
    await waitFor(() => expect(h.detector.suspended).toBe(false))
  })

  it('a failed turn leaves the detector live, and the next wake recovers it', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    act(() => h.emit({ type: 'error', kind: 'session', error: new Error('dropped') }))
    await waitFor(() => expect(result.current.status).toBe('error'))
    // Not deafened until someone taps the error card.
    await waitFor(() => expect(h.detector.suspended).toBe(false))

    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(result.current.error).toBeNull()
  })

  it('push-to-talk still works with wake word armed', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      await result.current.startTurn()
    })
    expect(result.current.status).toBe('listening')
    expect(h.session.connect).toHaveBeenCalledTimes(1)
  })

  it('push-to-talk still works when the detector is unavailable', async () => {
    h.detector.startBehavior = () => Promise.reject(new Error('no onnxruntime-web'))
    const { result } = renderHook(() => useVoiceSession(options))
    await waitFor(() => expect(result.current.wake.state).toBe('error'))

    await act(async () => {
      await result.current.startTurn()
    })
    expect(result.current.status).toBe('listening')
  })

  it('repeated detections do not open concurrent sessions', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
      h.fireWake()
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.session.connect).toHaveBeenCalledTimes(1)
  })

  it('a detection during an active turn is ignored', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      await result.current.startTurn()
    })
    expect(result.current.status).toBe('listening')

    await act(async () => {
      h.fireWake()
    })
    expect(h.session.connect).toHaveBeenCalledTimes(1)
  })

  it('a detection while the assistant is speaking cannot start another session', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      await result.current.startTurn()
    })
    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    await waitFor(() => expect(result.current.status).toBe('speaking'))

    await act(async () => {
      h.fireWake()
    })
    expect(h.session.connect).toHaveBeenCalledTimes(1)
  })

  it('with barge-in on, a detection during a reply cuts it and opens a new wake turn', async () => {
    const { result } = await renderArmed()
    act(() => result.current.setBargeIn(true))
    await act(async () => {
      await result.current.startTurn()
    })
    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    await waitFor(() => expect(result.current.status).toBe('speaking'))
    // The detector is live while the reply plays.
    await waitFor(() => expect(h.detector.suspended).toBe(false))

    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.session.close).toHaveBeenCalled() // the reply's session is dropped
    expect(h.session.connect).toHaveBeenCalledTimes(2)
    expect(result.current.activationStyle).toBe('wake')
    expect(localStorage.getItem('mission-control.wake-barge-in')).toBe('on')
    // Barge-in relies on the array, not Chrome, for echo cancellation.
    expect(h.setEchoCancellation).toHaveBeenLastCalledWith(false)
  })

  it('barge-in silences the reply before the wake gate answers, even when it rejects', async () => {
    let answer: (decision: string) => void = () => {}
    const verdict = vi.fn(
      () => new Promise((resolve) => (answer = (decision) => resolve({ ok: true, json: async () => ({ decision }) }))),
    )
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) =>
        url.endsWith('/api/voice/wake/verdict') ? verdict() : { ok: true, json: async () => WAKE_CONFIG },
      ) as unknown as typeof fetch,
    )
    const { result } = await renderArmed()
    act(() => result.current.setBargeIn(true))
    await act(async () => {
      await result.current.startTurn()
    })
    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    await waitFor(() => expect(result.current.status).toBe('speaking'))

    act(() => h.fireWake())
    // Silenced synchronously on the fire — the verdict is still outstanding.
    expect(h.session.close).toHaveBeenCalled()
    expect(verdict).toHaveBeenCalledTimes(1)
    await act(async () => answer('reject'))
    await waitFor(() => expect(result.current.status).toBe('armed'))
    expect(h.session.connect).toHaveBeenCalledTimes(1) // no new turn
  })

  it('with barge-in off, the detector stays suspended while a reply plays', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      await result.current.startTurn()
    })
    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    await waitFor(() => expect(result.current.status).toBe('speaking'))
    expect(h.detector.suspended).toBe(true)
  })

  it('"Mission Control, stop" ends the turn silently, even once the reply has started', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    act(() => h.emit({ type: 'user-transcript', text: 'Mission Control, stop.', final: true }))

    await waitFor(() => expect(result.current.status).toBe('armed'))
    expect(h.session.close).toHaveBeenCalled()
    expect(result.current.error).toBeNull()
  })

  it('carries the wake candidate id to the verdict, the debug capture and an early "never mind"', async () => {
    const posts: { url: string; body: Record<string, unknown> }[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.body) posts.push({ url, body: JSON.parse(String(init.body)) })
        return { ok: true, json: async () => (url.endsWith('/verdict') ? { decision: 'accept' } : WAKE_CONFIG) }
      }) as unknown as typeof fetch,
    )
    h.detector.retained = ['AAAAAAAAAAA=']
    const { result } = await renderArmed()
    await act(async () => {
      h.detector.onWake({ score: 0.9, at: performance.now(), candidateId: 'abc123def456' })
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    act(() => h.emit({ type: 'user-transcript', text: 'Mission Control, never mind', final: true }))
    await waitFor(() => expect(result.current.status).toBe('armed'))

    const body = (suffix: string) => posts.find((p) => p.url.endsWith(suffix))?.body
    expect(body('/api/voice/wake/verdict')).toMatchObject({ candidate_id: 'abc123def456' })
    expect(body('/api/voice/wake/label')).toEqual({ label: 'false_wake', candidate_id: 'abc123def456' })
    expect(body('/api/voice/debug/capture')).toMatchObject({
      via_wake: true,
      wake_candidate_id: 'abc123def456',
      outcome: 'stopped',
      stop_kind: 'voice',
      stop_after_reply_s: null,
    })
  })

  it("holds a wake turn's reply until the transcript carries a command, then plays it", async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300))
      for (let i = 0; i < 6; i += 1) h.level(0.09) // background speech opens the content gate
    })
    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    expect(result.current.status).not.toBe('speaking') // held
    act(() => h.emit({ type: 'user-transcript', text: "Mission Control, what's on today?", final: true }))
    await waitFor(() => expect(result.current.status).toBe('speaking'))
  })

  it('drops a wake turn silently when the reply finishes with no command transcript', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300))
      for (let i = 0; i < 6; i += 1) h.level(0.09) // background speech opens the content gate
    })
    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'audio', data: 'aGk=' }))
    act(() => h.emit({ type: 'generation-complete' }))
    expect(result.current.status).not.toBe('speaking')
    // Real 2.5 s grace (REPLY_HOLD_GRACE_MS), then a silent drop.
    await waitFor(() => expect(result.current.status).toBe('armed'), { timeout: 4_000 })
    expect(result.current.error).toBeNull()
  })

  describe('interim wake gate verdict', () => {
    function stubVerdict(decision: 'accept' | 'hold' | 'reject') {
      const verdict = vi.fn(async () => ({ ok: true, json: async () => ({ decision, reasons: [] }) }))
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) =>
          url.endsWith('/api/voice/wake/verdict') ? verdict() : { ok: true, json: async () => WAKE_CONFIG },
        ) as unknown as typeof fetch,
      )
      return verdict
    }

    async function heldReplyWith(decision: 'hold' | 'accept', transcript: string) {
      stubVerdict(decision)
      const { result } = await renderArmed()
      await act(async () => {
        h.fireWake()
      })
      await waitFor(() => expect(result.current.status).toBe('listening'))
      await act(async () => {
        await new Promise((r) => setTimeout(r, 300))
        for (let i = 0; i < 6; i += 1) h.level(0.09)
      })
      act(() => result.current.stopTurn())
      act(() => h.emit({ type: 'audio', data: 'aGk=' }))
      act(() => h.emit({ type: 'user-transcript', text: transcript, final: true }))
      return result
    }

    it('a rejected fire never opens a turn', async () => {
      const verdict = stubVerdict('reject')
      const { result } = await renderArmed()
      await act(async () => {
        h.fireWake()
      })
      await waitFor(() => expect(verdict).toHaveBeenCalled())
      expect(result.current.status).toBe('armed')
      expect(h.session.close).not.toHaveBeenCalled()
    })

    it('a held turn drops a transcript with no "…control" lead (audiobook leak)', async () => {
      const result = await heldReplyWith('hold', 'Dark Side.')
      await waitFor(() => expect(result.current.status).toBe('armed'))
      expect(result.current.error).toBeNull()
    })

    it('a held turn releases its reply when the transcript opens with "…control"', async () => {
      const result = await heldReplyWith('hold', "condition control, what's on today?")
      await waitFor(() => expect(result.current.status).toBe('speaking'))
    })

    it('a held turn whose keyword and command were transcribed as two items releases its reply', async () => {
      // 2026-12-10 15:55: "Mission Control … cancel the timer" with a pause; the
      // provider VAD split it into two items. The relay provider keeps the first
      // as a prefix, so the second final still opens with the keyword.
      stubVerdict('hold')
      const { result } = await renderArmed()
      await act(async () => {
        h.fireWake()
      })
      await waitFor(() => expect(result.current.status).toBe('listening'))
      act(() => h.emit({ type: 'user-transcript', text: 'Mission Control.', final: true }))
      expect(result.current.status).toBe('listening')
      await act(async () => {
        await new Promise((r) => setTimeout(r, 300))
        for (let i = 0; i < 6; i += 1) h.level(0.09)
      })
      act(() => result.current.stopTurn())
      act(() => h.emit({ type: 'audio', data: 'aGk=' }))
      act(() =>
        h.emit({ type: 'user-transcript', text: 'Mission Control. Cancel the timer.', final: true }),
      )
      await waitFor(() => expect(result.current.status).toBe('speaking'))
    })

    it('an accepted turn needs no keyword', async () => {
      const result = await heldReplyWith('accept', 'This is from the room behind.')
      await waitFor(() => expect(result.current.status).toBe('speaking'))
    })
  })

  it('"stop the timer" is a real request, not a stop command', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    act(() => h.emit({ type: 'user-transcript', text: 'Mission Control, stop the timer.', final: true }))
    expect(result.current.status).toBe('listening')
  })

  it('a wake turn with no content speech is dismissed silently, never asking for a reply', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    // The person walked away / it was a false wake — Stop with nothing said.
    act(() => result.current.stopTurn())
    await waitFor(() => expect(result.current.status).toBe('armed'))
    // No `activity-end` → the provider is never asked to answer an empty turn.
    expect(h.session.endActivity).not.toHaveBeenCalled()
    expect(h.detector.suspended).toBe(false)
  })

  it('a long pause between keyword and command does not end the turn (content gate)', async () => {
    vi.useFakeTimers()
    try {
      const hook = renderHook(() => useVoiceSession(options))
      await vi.waitFor(() => expect(h.detector.started).toBe(true))
      await act(async () => {
        h.fireWake()
        await Promise.resolve()
      })
      await vi.waitFor(() => expect(hook.result.current.status).toBe('listening'))

      // 2.5 s of silence after "Mission Control" — provider VAD would endpoint
      // here, but the content gate holds the turn open.
      await act(async () => {
        vi.advanceTimersByTime(2_500)
        h.emit({ type: 'speech-stopped' })
      })
      expect(hook.result.current.status).toBe('listening')
      expect(h.session.endActivity).not.toHaveBeenCalled()

      // The command finally arrives — the gate opens and a later end-of-speech
      // now finalises the turn.
      await act(async () => {
        h.emit({ type: 'user-transcript', text: "Mission Control, what's tomorrow?", final: true })
      })
      await act(async () => {
        vi.advanceTimersByTime(700)
        h.emit({ type: 'speech-stopped' })
      })
      await vi.waitFor(() => expect(h.session.endActivity).toHaveBeenCalledTimes(1))
    } finally {
      vi.useRealTimers()
    }
  })

  it('a wake turn over a loud, steady pipe ends once the command does, not at the 15 s cap', async () => {
    vi.useFakeTimers()
    try {
      const hook = renderHook(() => useVoiceSession(options))
      await vi.waitFor(() => expect(h.detector.started).toBe(true))
      await act(async () => {
        h.fireWake()
        await Promise.resolve()
      })
      await vi.waitFor(() => expect(hook.result.current.status).toBe('listening'))

      // 2026-12-02 19:15: a ceiling pipe at ~0.031 RMS, the command 4–6 dB over it.
      const pipe = [0.031, 0.033, 0.03, 0.032, 0.034, 0.031, 0.033, 0.03]
      const feed = async (levels: number[]) => {
        for (const rms of levels) {
          await act(async () => {
            h.level(rms)
            vi.advanceTimersByTime(100)
          })
        }
      }
      await feed(pipe)
      await feed([0.06, 0.091, 0.063, 0.057, 0.062, 0.058])
      expect(h.session.endActivity).not.toHaveBeenCalled()
      await feed([...pipe, ...pipe]) // 1.6 s back on the pipe: past the 1.2 s backstop
      expect(h.session.endActivity).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('abandons silently when no content arrives within the content-gate timeout', async () => {
    vi.useFakeTimers()
    try {
      const hook = renderHook(() => useVoiceSession(options))
      await vi.waitFor(() => expect(h.detector.started).toBe(true))
      await act(async () => {
        h.fireWake()
        await Promise.resolve()
      })
      await vi.waitFor(() => expect(hook.result.current.status).toBe('listening'))

      await act(async () => {
        vi.advanceTimersByTime(3_500)
      })
      await vi.waitFor(() => expect(hook.result.current.status).toBe('armed'))
      expect(h.session.endActivity).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('a wake turn whose only transcript is the keyword is abandoned', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    await act(() => {
      h.emit({ type: 'user-transcript', text: 'Mission Control', final: true })
    })
    act(() => result.current.stopTurn())
    await waitFor(() => expect(result.current.status).toBe('armed'))
    expect(h.session.endActivity).not.toHaveBeenCalled()
  })

  it('content speech on the live mic opens the gate', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    // Past AEC settle, a sustained run of clear speech-level frames (well above
    // both the fixed content bar and any plausible room floor).
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300))
      for (let i = 0; i < 6; i += 1) h.level(0.09)
    })
    expect(result.current.status).toBe('listening')
    // The gate is open now: an explicit stop submits the turn.
    act(() => result.current.stopTurn())
    await waitFor(() => expect(h.session.endActivity).toHaveBeenCalledTimes(1))
  })

  it('a quiet talker in a quiet room opens the gate (around-the-corner level)', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    // 2026-12-03 couch capture: a ~0.0016 RMS room floor, then a command from
    // around a corner at ~0.015–0.035 — never three frames over the old 0.03 bar.
    await act(async () => {
      for (let i = 0; i < 4; i += 1) h.level(0.0016)
      await new Promise((r) => setTimeout(r, 300))
      for (const rms of [0.029, 0.021, 0.016, 0.013, 0.034, 0.024]) h.level(rms)
    })
    act(() => result.current.stopTurn())
    await waitFor(() => expect(h.session.endActivity).toHaveBeenCalledTimes(1))
  })

  it('steady far-field room noise does not open the content gate', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))

    // A far-field mic on an open passthrough gate sits around 0.012–0.018 RMS
    // between words — above the ordinary SPEECH_RMS (0.01), below the wake
    // content bar. The keyword→command silence must not read as the command.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300))
      for (let i = 0; i < 20; i += 1) h.level(i % 2 ? 0.017 : 0.012)
    })
    expect(result.current.status).toBe('listening')
    // Gate never opened → an explicit stop abandons, never asks for a reply.
    act(() => result.current.stopTurn())
    await waitFor(() => expect(result.current.status).toBe('armed'))
    expect(h.session.endActivity).not.toHaveBeenCalled()
  })

  it('requests the wake surface so the backend can clamp endpointing', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.session.surface).toBe('kiosk-wake')
  })

  it('suppresses the listening cue for a wake turn but keeps it for push-to-talk', async () => {
    const { result } = await renderArmed()
    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.playTestTone).not.toHaveBeenCalled()
    expect(result.current.activationStyle).toBe('wake')

    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'turn-complete' }))
    await waitFor(() => expect(result.current.status).toBe('armed'))

    await act(async () => {
      await result.current.startTurn()
    })
    expect(h.playTestTone).toHaveBeenCalledTimes(1)
    expect(result.current.activationStyle).toBe('ptt')
  })

  it('disabling wake word disposes the detector and stops detection', async () => {
    const { result } = await renderArmed()
    act(() => result.current.setWakeEnabled(false))
    await waitFor(() => expect(h.detector.disposed).toBe(true))
    await waitFor(() => expect(result.current.status).toBe('idle'))
    expect(result.current.wake.state).toBe('off')
  })

  it('exposes the wake-word bake-off: provider + selectable back ends, and switches via PUT', async () => {
    const put = vi.fn(async () => ({ ok: true, json: async () => ({ ...WAKE_CONFIG, provider: 'azure' }) }))
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init?: RequestInit) =>
        init?.method === 'PUT' ? put() : { ok: true, json: async () => WAKE_CONFIG },
      ) as unknown as typeof fetch,
    )
    const { result } = await renderArmed()
    expect(result.current.wake.provider).toBe('openwakeword')
    expect(result.current.wake.providers.map((p) => p.id)).toEqual(['openwakeword', 'azure'])

    await act(async () => {
      await result.current.setWakeProvider('azure')
    })
    expect(put).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(result.current.wake.provider).toBe('azure'))
  })

  it('invoke gate on: a wake drives connecting → listening, and the gate is told `done` at turn end', async () => {
    // The provider stays openWakeWord; the Invoke gate is layered on top.
    stubWakeConfig({ ...WAKE_CONFIG, invoke_gate_configured: true, invoke_gate_enabled: true })
    const { result } = await renderArmed()
    expect(result.current.wake.provider).toBe('openwakeword')
    expect(result.current.wake.invokeGateEnabled).toBe(true)

    await act(async () => {
      h.fireWake()
    })
    await waitFor(() => expect(result.current.status).toBe('listening'))
    expect(h.session.connect).toHaveBeenCalledTimes(1)

    act(() => result.current.stopTurn())
    act(() => h.emit({ type: 'turn-complete' }))
    await waitFor(() => expect(result.current.status).toBe('armed'))
    expect(h.detector.endActivationCalls).toBeGreaterThan(0)
  })

  it('does not arm when the backend reports wake word disabled', async () => {
    stubWakeConfig({ ...WAKE_CONFIG, enabled: false })
    const { result } = renderHook(() => useVoiceSession(options))
    await waitFor(() => expect(result.current.wake.available).toBe(false))
    // give any stray effect a chance
    await act(async () => {
      await Promise.resolve()
    })
    expect(h.detector.started).toBe(false)
    expect(result.current.status).toBe('idle')
  })

  it('tears the detector down on unmount (clean restart state)', async () => {
    const { unmount } = await renderArmed()
    unmount()
    expect(h.detector.disposed).toBe(true)
    expect(h.detector.running).toBe(false)
  })
})

describe('wake turn end-of-speech', () => {
  /** A pre-roll at 16 kHz: room tone, then "Mission Control" up to the fire,
   *  then (optionally) the command spoken while the session connected. */
  function preroll(segments: [ms: number, amplitude: number][]): string[] {
    return segments.map(([ms, amplitude]) => {
      const samples = new Float32Array(Math.round((16_000 * ms) / 1000))
      for (let i = 0; i < samples.length; i += 1) samples[i] = amplitude * Math.sin(i / 3)
      return floatToPcm16Base64(samples)
    })
  }

  async function openWakeTurn(retained: string[]) {
    h.detector.retained = retained
    const hook = renderHook(() => useVoiceSession(options))
    await vi.waitFor(() => expect(h.detector.started).toBe(true))
    await act(async () => {
      h.fireWake()
      await Promise.resolve()
    })
    await vi.waitFor(() => expect(hook.result.current.status).toBe('listening'))
    return hook
  }

  it('a provider stop well past the keyword ends the turn on the stop itself', async () => {
    vi.useFakeTimers()
    try {
      // 2 s pre-roll flushed at the fire: the keyword ends ~2000 ms into the session audio.
      await openWakeTurn(preroll([[400, 0.002], [1_600, 0.1]]))
      await act(async () => {
        // The keyword's own stop (speech ended ~1500 ms) stays ignored...
        h.emit({ type: 'speech-started', audio_ms: 700 })
        h.emit({ type: 'speech-stopped', audio_ms: 2_000 })
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
      // ...a command's (speech ended ~2900 ms) ends it with no transcript wait,
      // even though the level never cleared the content bar.
      await act(async () => {
        h.emit({ type: 'speech-started', audio_ms: 2_100 })
        h.emit({ type: 'speech-stopped', audio_ms: 3_400 })
      })
      expect(h.session.endActivity).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a short stop just past the keyword is kept and ends the turn when the transcript confirms it', async () => {
    vi.useFakeTimers()
    try {
      await openWakeTurn(preroll([[400, 0.002], [1_600, 0.1]]))
      await act(async () => {
        // Speech ended ~2270 ms: past the keyword margin, short of proving a command.
        h.emit({ type: 'speech-started', audio_ms: 2_100 })
        h.emit({ type: 'speech-stopped', audio_ms: 2_770 })
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
      await act(async () => {
        h.emit({ type: 'user-transcript', text: "Mission Control, what's tomorrow?", final: true })
      })
      // No backstop wait: the provider's end-of-speech already happened.
      expect(h.session.endActivity).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a keyword-only stop does not end the turn when the transcript lands', async () => {
    vi.useFakeTimers()
    try {
      await openWakeTurn(preroll([[400, 0.002], [1_600, 0.1]]))
      await act(async () => {
        h.emit({ type: 'speech-started', audio_ms: 700 })
        h.emit({ type: 'speech-stopped', audio_ms: 2_100 })
        h.emit({ type: 'user-transcript', text: "Mission Control, what's", final: true })
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it("a close talker's keyword tail opening the mic gate does not let the keyword's stop end the turn", async () => {
    vi.useFakeTimers()
    try {
      // 2026-12-09: the keyword ends ~2000 ms into the session audio; its tail on
      // the live mic clears the content bar and opens the gate...
      await openWakeTurn(preroll([[400, 0.002], [1_600, 0.1]]))
      await act(async () => {
        for (let i = 0; i < 8; i += 1) {
          vi.advanceTimersByTime(100)
          h.level(0.09)
        }
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
      // ...then the provider reports the keyword's end (speech ended ~2000 ms).
      await act(async () => {
        h.emit({ type: 'speech-started', audio_ms: 700 })
        h.emit({ type: 'speech-stopped', audio_ms: 2_500 })
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
      // The command after the pause still ends on its own stop.
      await act(async () => {
        vi.advanceTimersByTime(1_500)
        h.emit({ type: 'speech-started', audio_ms: 2_700 })
        h.emit({ type: 'speech-stopped', audio_ms: 4_200 })
      })
      expect(h.session.endActivity).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('speech resuming after a command stop cancels the early end', async () => {
    vi.useFakeTimers()
    try {
      await openWakeTurn(preroll([[400, 0.002], [1_600, 0.1]]))
      await act(async () => {
        h.emit({ type: 'speech-started', audio_ms: 2_100 })
        h.emit({ type: 'speech-stopped', audio_ms: 2_770 })
        h.emit({ type: 'speech-started', audio_ms: 2_900 })
        h.emit({ type: 'user-transcript', text: 'Mission Control, set a timer', final: true })
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
      // The provider still owns the end: its next stop finalises.
      await act(async () => {
        vi.advanceTimersByTime(700)
        h.emit({ type: 'speech-stopped', audio_ms: 5_000 })
      })
      expect(h.session.endActivity).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a transcript-opened gate measures the silence hold from the last speech, not its arrival', async () => {
    vi.useFakeTimers()
    try {
      // The whole command was in the pre-roll; the live mic only hears the room.
      await openWakeTurn(preroll([[400, 0.002], [1_600, 0.1], [800, 0.08]]))
      const feed = async (frames: number) => {
        for (let i = 0; i < frames; i += 1) {
          await act(async () => {
            h.level(0.002)
            vi.advanceTimersByTime(100)
          })
        }
      }
      await feed(15) // 1.5 s of room tone after the handoff
      await act(async () => {
        h.emit({ type: 'user-transcript', text: "Mission Control, what's tomorrow?", final: true })
      })
      expect(h.session.endActivity).not.toHaveBeenCalled()
      // Well past 1.2 s since the last speech: the next frame ends it (it used
      // to wait a fresh 1.2 s from the transcript).
      await feed(1)
      expect(h.session.endActivity).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })
})
