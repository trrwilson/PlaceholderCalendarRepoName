import { useCallback, useEffect, useRef, useState } from 'react'

import { micSource } from '../audio'
import { WakeScoreReporter, postVoiceDiagnostic, postWakeCandidate } from '../diagnostics'
import {
  createWakeDetector,
  WakeUnavailableError,
  type WakeDetector,
  type WakeEvent,
  type WakeProviderId,
  type WakeProviderInfo,
} from './detector'

/** Mirrors the backend `WakeWordConfig` (GET /api/voice/wake-config). */
interface WakeConfigResponse {
  enabled: boolean
  phrase: string
  threshold: number
  cooldown_ms: number
  provider: WakeProviderId
  providers: WakeProviderInfo[]
  model_path: string
  models_base_url: string
  /** The additive on-device Invoke gate (in front of the selected provider). */
  invoke_gate_configured?: boolean
  invoke_gate_enabled?: boolean
  /** Informational for Settings diagnostics; the kiosk talks to the backend bridge. */
  invoke_gate_host?: string
  invoke_gate_audio_port?: number
  invoke_gate_control_port?: number
  /** Cascade stage 1: episodes peaking at or above this are logged as candidates. */
  candidate_threshold?: number
}

export type WakeState =
  | 'off' // feature disabled by config, by the user, or voice is unavailable
  | 'loading' // fetching config / loading the model / acquiring the mic
  | 'armed' // listening locally for the wake phrase
  | 'suspended' // a voice turn is in progress — not listening
  | 'error' // the detector could not start or has failed; push-to-talk is unaffected

export interface WakeDiagnostics {
  state: WakeState
  /** True when the backend config permits wake word (both flags + intended model). */
  available: boolean
  /** The user's on/off choice (persisted); only meaningful when `available`. */
  userEnabled: boolean
  phrase: string
  /** The active detection back end. */
  provider: WakeProviderId
  /** Every selectable detection back end, for the Settings picker. */
  providers: WakeProviderInfo[]
  /** The additive Invoke gate can be turned on (a host is configured). */
  invokeGateConfigured: boolean
  /** The additive Invoke gate is on, in front of the selected provider. Default off. */
  invokeGateEnabled: boolean
  /** A provider / gate switch is in flight. */
  busy: boolean
  detail: string | null
  lastScore: number | null
  lastDetectionAt: number | null
  /** The score a detection must reach: this browser's override, else the backend's. */
  threshold: number
  /** True when this browser has its own threshold (Settings slider). */
  thresholdOverridden: boolean
  /** wake → "Listening" acknowledgement, for the most recent activation. */
  activationLatencyMs: number | null
}

interface Options {
  apiBaseUrl: string
  /** True while a voice turn is connecting / listening / thinking / speaking. */
  voiceBusy: boolean
  /** Called when the wake phrase is heard while armed. */
  onWake: (event: WakeEvent) => void
}

const USER_PREF_KEY = 'mission-control.wake-word'
/** Per-browser detection threshold override (Settings slider), like the on/off pref. */
const THRESHOLD_PREF_KEY = 'mission-control.wake-threshold'
export const THRESHOLD_MIN = 0.4
export const THRESHOLD_MAX = 0.9

function readThresholdPref(): number | null {
  try {
    const raw = localStorage.getItem(THRESHOLD_PREF_KEY)
    const value = raw == null ? NaN : Number(raw)
    return Number.isFinite(value) ? Math.min(THRESHOLD_MAX, Math.max(THRESHOLD_MIN, value)) : null
  } catch {
    return null
  }
}
// A one-shot failure of either loop below (the backend not answering yet at
// kiosk page-load, a network blip) must not permanently disable wake word for
// the rest of this always-on session — both retry with capped backoff instead
// of latching an error forever.
const CONFIG_RETRY_INITIAL_MS = 3_000
const CONFIG_RETRY_MAX_MS = 30_000
const DETECTOR_RETRY_INITIAL_MS = 2_000
const DETECTOR_RETRY_MAX_MS = 30_000

function readUserPref(): boolean {
  try {
    return localStorage.getItem(USER_PREF_KEY) !== 'off'
  } catch {
    return true
  }
}

/**
 * Owns the local wake-word detector: fetches its config, brings the detector up
 * when the feature is enabled and idle, suspends it during a voice turn and
 * while the assistant is speaking (no self-triggering, no barge-in loop), and
 * exposes diagnostics for Settings.
 *
 * A detector failure is contained here — it flips this hook to `error` and
 * leaves the rest of the voice stack, push-to-talk included, working.
 */
export function useWakeWord({ apiBaseUrl, voiceBusy, onWake }: Options) {
  const [config, setConfig] = useState<WakeConfigResponse | null>(null)
  const [configFailed, setConfigFailed] = useState(false)
  const [providerBusy, setProviderBusy] = useState(false)
  const [userEnabled, setUserEnabled] = useState(readUserPref)
  const [thresholdOverride, setThresholdOverride] = useState<number | null>(readThresholdPref)
  const [state, setState] = useState<WakeState>('off')
  const [detail, setDetail] = useState<string | null>(null)
  const [lastScore, setLastScore] = useState<number | null>(null)
  const [lastDetectionAt, setLastDetectionAt] = useState<number | null>(null)
  const [activationLatencyMs, setActivationLatencyMs] = useState<number | null>(null)

  const detectorRef = useRef<WakeDetector | null>(null)
  const pendingWakeAtRef = useRef<number | null>(null)
  const onWakeRef = useRef(onWake)
  onWakeRef.current = onWake
  const voiceBusyRef = useRef(voiceBusy)
  voiceBusyRef.current = voiceBusy

  const available = !!config?.enabled && !configFailed
  const shouldRun = available && userEnabled

  // Build-relevant fields, pulled out as stable primitives for the detector
  // effect's deps. `shouldRun` already implies `config` exists and is enabled.
  // Toggling `invokeGateEnabled` DOES rebuild the detector (wrap / unwrap the
  // gate) — a deliberate, rare mode change.
  const provider = config?.provider ?? 'openwakeword'
  const modelPath = config?.model_path ?? ''
  const modelsBaseUrl = config?.models_base_url ?? ''
  const threshold = thresholdOverride ?? config?.threshold ?? 0.5
  const cooldownMs = config?.cooldown_ms ?? 2_000
  const candidateThreshold = config?.candidate_threshold
  const invokeGateEnabled = config?.invoke_gate_enabled ?? false

  useEffect(() => {
    let cancelled = false
    let retryTimer: ReturnType<typeof setTimeout> | null = null
    let retryDelayMs = CONFIG_RETRY_INITIAL_MS

    const load = () => {
      fetch(`${apiBaseUrl}/api/voice/wake-config`)
        .then((r) => (r.ok ? (r.json() as Promise<WakeConfigResponse>) : Promise.reject(new Error(String(r.status)))))
        .then((c) => {
          if (cancelled) return
          setConfigFailed(false)
          setConfig(c)
        })
        .catch(() => {
          if (cancelled) return
          setConfigFailed(true)
          retryTimer = setTimeout(() => {
            retryDelayMs = Math.min(retryDelayMs * 2, CONFIG_RETRY_MAX_MS)
            load()
          }, retryDelayMs)
        })
    }
    load()
    return () => {
      cancelled = true
      if (retryTimer) clearTimeout(retryTimer)
    }
  }, [apiBaseUrl])

  // Bring the detector up / tear it down as the feature is enabled or disabled.
  useEffect(() => {
    if (!shouldRun) {
      detectorRef.current?.dispose()
      detectorRef.current = null
      setState('off')
      return
    }
    let disposed = false
    let retryTimer: ReturnType<typeof setTimeout> | null = null
    let retryDelayMs = DETECTOR_RETRY_INITIAL_MS

    const scheduleRetry = () => {
      if (disposed || retryTimer) return
      retryTimer = setTimeout(() => {
        retryTimer = null
        retryDelayMs = Math.min(retryDelayMs * 2, DETECTOR_RETRY_MAX_MS)
        detectorRef.current?.dispose()
        detectorRef.current = null
        bringUp()
      }, retryDelayMs)
    }

    const bringUp = () => {
      if (disposed) return
      setState('loading')
      setDetail(null)
      const detector = createWakeDetector(
        {
          provider,
          apiBaseUrl,
          modelPath,
          modelsBaseUrl,
          threshold,
          cooldownMs,
          invokeGateEnabled,
          candidateThreshold,
        },
        micSource,
      )
      detectorRef.current = detector
      // Live scores to the backend voice trace: each second's peak at >= 0.3,
      // and every fire. The Azure detector only ever reports 1.0 on a fire.
      const scores = new WakeScoreReporter((peak) =>
        postVoiceDiagnostic(apiBaseUrl, 'wake-score', { provider, peak: Math.round(peak * 1000) / 1000, threshold }),
      )
      detector
        .start({
          onWake: (event) => {
            if (disposed) return
            postVoiceDiagnostic(apiBaseUrl, 'wake-fired', { provider, score: Math.round(event.score * 1000) / 1000, threshold })
            pendingWakeAtRef.current = event.at
            setLastScore(event.score)
            setLastDetectionAt(Date.now())
            onWakeRef.current(event)
          },
          onCandidate: (candidate) => {
            if (disposed) return
            postWakeCandidate(apiBaseUrl, {
              id: candidate.id,
              scores: candidate.scores,
              provider,
              peak: Math.round(candidate.peak * 1000) / 1000,
              threshold,
              fired: candidate.fired,
              pcm: candidate.pcm,
            })
          },
          onScore: (score) => {
            if (disposed) return
            setLastScore(score)
            scores.score(score)
          },
          // A detector that started fine can still fail later (the socket
          // went stale, the backend restarted) — retry rather than sitting
          // in `error` for the rest of the kiosk session.
          onError: (error) => {
            if (disposed) return
            setState('error')
            setDetail(error.message)
            scheduleRetry()
          },
        })
        .then(() => {
          if (disposed) return
          retryDelayMs = DETECTOR_RETRY_INITIAL_MS
          setState(voiceBusyRef.current ? 'suspended' : 'armed')
        })
        .catch((cause: unknown) => {
          if (disposed) return
          detectorRef.current = null
          setState('error')
          setDetail(
            cause instanceof WakeUnavailableError
              ? cause.message
              : cause instanceof Error
                ? cause.message
                : 'wake detector failed to start',
          )
          scheduleRetry()
        })
    }

    bringUp()

    return () => {
      disposed = true
      if (retryTimer) clearTimeout(retryTimer)
      detectorRef.current?.dispose()
      detectorRef.current = null
    }
  }, [
    shouldRun,
    apiBaseUrl,
    provider,
    modelPath,
    modelsBaseUrl,
    threshold,
    cooldownMs,
    invokeGateEnabled,
    candidateThreshold,
  ])

  // Suspend during a turn / assistant speech; resume (arm) when idle again.
  useEffect(() => {
    const detector = detectorRef.current
    if (!detector || !detector.running) return
    if (voiceBusy) {
      detector.suspend()
      setState((s) => (s === 'error' || s === 'off' || s === 'loading' ? s : 'suspended'))
    } else {
      detector.resume()
      setState((s) => (s === 'error' || s === 'off' || s === 'loading' ? s : 'armed'))
    }
  }, [voiceBusy])

  useEffect(
    () => () => {
      detectorRef.current?.dispose()
      detectorRef.current = null
    },
    [],
  )

  /** Set (or with `null`, clear) this browser's detection threshold. Restarts the
   *  detector with the new value — commit on release, not on every slider step. */
  const setThreshold = useCallback((next: number | null) => {
    const value = next == null ? null : Math.min(THRESHOLD_MAX, Math.max(THRESHOLD_MIN, Math.round(next * 100) / 100))
    try {
      if (value == null) localStorage.removeItem(THRESHOLD_PREF_KEY)
      else localStorage.setItem(THRESHOLD_PREF_KEY, String(value))
    } catch {
      // best effort; the in-memory choice still applies for this session
    }
    setThresholdOverride(value)
  }, [])

  const setEnabled = useCallback((next: boolean) => {
    try {
      localStorage.setItem(USER_PREF_KEY, next ? 'on' : 'off')
    } catch {
      // best effort; the in-memory choice still applies for this session
    }
    setUserEnabled(next)
  }, [])

  /**
   * Switch the detection back end (the wake-word bake-off A/B control). PUTs the
   * choice — a process-memory override on the backend — and applies the fresh
   * config, which re-runs the detector effect and swaps the detector.
   */
  const setProvider = useCallback(
    async (provider: WakeProviderId) => {
      setProviderBusy(true)
      try {
        const response = await fetch(`${apiBaseUrl}/api/voice/wake-config`, {
          method: 'PUT',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ provider }),
        })
        if (response.ok) {
          setConfig((await response.json()) as WakeConfigResponse)
        }
      } catch {
        // leave the current config in place; the switch simply didn't take
      } finally {
        setProviderBusy(false)
      }
    },
    [apiBaseUrl],
  )

  /**
   * Toggle the additive Invoke gate (default off). PUTs the choice — a
   * process-memory override — and applies the fresh config, which re-runs the
   * detector effect to wrap / unwrap the gate around the selected detector.
   */
  const setGateEnabled = useCallback(
    async (next: boolean) => {
      setProviderBusy(true)
      try {
        const response = await fetch(`${apiBaseUrl}/api/voice/wake-config`, {
          method: 'PUT',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ invoke_gate_enabled: next }),
        })
        if (response.ok) {
          setConfig((await response.json()) as WakeConfigResponse)
        }
      } catch {
        // leave the current config in place; the toggle simply didn't take
      } finally {
        setProviderBusy(false)
      }
    },
    [apiBaseUrl],
  )

  /** Everything heard since the wake phrase, as base64 PCM16 chunks to flush into the session. */
  const takeRetainedAudio = useCallback((targetRate?: number): string[] => {
    return detectorRef.current?.takeRetainedAudio(targetRate) ?? []
  }, [])

  /** Tell the wake detector an activated turn has ended (the gate wrapper sends `done`). */
  const endActivation = useCallback(() => {
    detectorRef.current?.endActivation?.()
  }, [])

  /** Forward a raw gate control command (no-op unless the Invoke gate is layered on). */
  const sendControl = useCallback((cmd: string, fields?: Record<string, unknown>) => {
    detectorRef.current?.sendControl?.(cmd, fields)
  }, [])

  /** Call when the activated turn reaches "Listening" — records wake→ack latency. */
  const reportActivated = useCallback(() => {
    const at = pendingWakeAtRef.current
    pendingWakeAtRef.current = null
    if (at != null) setActivationLatencyMs(Math.round(performance.now() - at))
  }, [])

  const diagnostics: WakeDiagnostics = {
    state,
    available,
    userEnabled,
    phrase: config?.phrase ?? 'Mission Control',
    provider: config?.provider ?? 'openwakeword',
    providers: config?.providers ?? [],
    invokeGateConfigured: config?.invoke_gate_configured ?? false,
    invokeGateEnabled: config?.invoke_gate_enabled ?? false,
    busy: providerBusy,
    detail,
    lastScore,
    lastDetectionAt,
    activationLatencyMs,
    threshold,
    thresholdOverridden: thresholdOverride != null,
  }

  return {
    diagnostics,
    setEnabled,
    setThreshold,
    setProvider,
    setGateEnabled,
    takeRetainedAudio,
    reportActivated,
    endActivation,
    sendControl,
  }
}
