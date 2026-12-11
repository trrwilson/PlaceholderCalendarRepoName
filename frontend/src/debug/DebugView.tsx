import { useCallback, useEffect, useRef, useState } from 'react'

import { useSuppressVoice } from '../voice/suppression'
import type { CollectionStatus, HumanWakeLabel, WakeReviewFilter, WakeReviewItem } from './types'
import { isWakeReviewSnapshot, mergeQueue } from './wakeReview'

/**
 * The Debug tab: hear and judge captured wake activations so a retrain only
 * learns from clips a person has vetted. Shows the latest activations and the
 * review queue (backend `needs_review`). A clip judged here stays listed, with
 * its verdict, until the tab is left — so a mis-tap can be undone or re-judged.
 * The tab only appears while `GET /api/voice/wake/review` answers
 * (`wake_review_enabled`).
 */

function formatWhen(iso: string | null): string {
  if (!iso) return 'Unknown time'
  const at = new Date(iso)
  const today = new Date()
  const time = at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  return at.toDateString() === today.toDateString() ? time : `${at.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' })} · ${time}`
}

const AUTO_TEXT: Record<string, string> = {
  likely_true: 'Auto: likely real',
  likely_false: 'Auto: likely false',
  probable_miss: 'Auto: probable miss',
  unknown: 'Auto: unsure',
}

const SIGNAL_TEXT: Record<string, string> = {
  'no-wake-phrase': 'no wake phrase heard',
  'marginal-score': 'near threshold',
}

/** The right-hand list's filters, in chip order (backend `FILTERS`). */
const FILTERS: { id: WakeReviewFilter; label: string; empty: string }[] = [
  { id: 'queue', label: 'Needs review', empty: 'Nothing waiting for review.' },
  { id: 'unlabelled', label: 'All unlabelled', empty: 'Every activation has been judged.' },
  { id: 'likely_true', label: 'Likely real', empty: 'No unjudged likely-real activations.' },
  { id: 'likely_false', label: 'Likely false', empty: 'No unjudged likely-false activations.' },
  { id: 'unsure', label: 'Unsure', empty: 'No unjudged unsure activations.' },
  { id: 'not_fired', label: 'Didn’t fire', empty: 'No unjudged near-misses.' },
  { id: 'labelled', label: 'Judged', empty: 'Nothing judged yet.' },
  { id: 'cat', label: '🐱 Cat', empty: 'No cats judged yet.' },
]

/** Wake detection stays off this long after playback stops: there is no echo
 * cancellation yet, and the detector scores a rolling window of recent audio. */
export const PLAYBACK_WAKE_HOLD_MS = 2000

interface RowProps {
  item: WakeReviewItem
  playing: boolean
  busy: boolean
  onPlay: () => void
  onJudge: (label: HumanWakeLabel) => void
  onInfo: () => void
}

const VERDICT = { true_wake: 'accepted', false_wake: 'rejected', cat: 'cat' } as const
const VERDICT_TEXT = { accepted: '✓ Accepted', rejected: '✕ Rejected', cat: '🐱 Cat' } as const

/** Cat head outline in the buttons' currentColor, so it themes like ✓ / ✕. */
function CatIcon() {
  return (
    <svg viewBox="0 0 24 24" width="1em" height="1em" aria-hidden focusable="false" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M4 3l4 4.5a9 9 0 0 1 8 0L20 3v9a8 8 0 0 1-16 0z" />
      <path d="M9 12v.5M15 12v.5M11 15.5l1 .8 1-.8M2 15l4 .5M2 18l4-.8M22 15l-4 .5M22 18l-4-.8" />
    </svg>
  )
}

function ClipRow({ item, playing, busy, onPlay, onJudge, onInfo }: RowProps) {
  const doubts = item.signals.map((signal) => SIGNAL_TEXT[signal]).filter(Boolean)
  if (item.auto_label === 'likely_true' && item.gate_decision === 'reject') doubts.push('gate rejected')
  const verdict = item.human_label ? VERDICT[item.human_label] : null
  return (
    <li className={`wake-clip${verdict ? ` is-${verdict}` : ''}`}>
      <div className="wake-clip-text">
        <p className="wake-clip-meta">
          <strong>{formatWhen(item.captured_at)}</strong>
          {item.score !== null && <span>score {item.score.toFixed(2)}</span>}
          <span>{verdict ? VERDICT_TEXT[verdict] : AUTO_TEXT[item.auto_label ?? ''] ?? 'Unlabelled'}</span>
          {!verdict && doubts.length > 0 && <span className="wake-clip-doubt">{doubts.join(', ')}</span>}
        </p>
        <p className={`wake-clip-transcript${item.transcript ? '' : ' is-empty'}`}>{item.transcript ? `“${item.transcript}”` : 'No speech transcribed'}</p>
      </div>
      <div className="wake-clip-actions">
        <button className="wake-action wake-play" onClick={onPlay} aria-pressed={playing} aria-label={playing ? 'Stop' : 'Play clip'}>{playing ? '■' : '▶'}</button>
        <button className="wake-action wake-accept" onClick={() => onJudge('true_wake')} disabled={busy} aria-pressed={item.human_label === 'true_wake'} aria-label={item.human_label === 'true_wake' ? 'Undo accept' : 'Accept: real wake'}>✓</button>
        <button className="wake-action wake-reject" onClick={() => onJudge('false_wake')} disabled={busy} aria-pressed={item.human_label === 'false_wake'} aria-label={item.human_label === 'false_wake' ? 'Undo reject' : 'Reject: false wake'}>✕</button>
        <button className="wake-action wake-cat" onClick={() => onJudge('cat')} disabled={busy} aria-pressed={item.human_label === 'cat'} aria-label={item.human_label === 'cat' ? 'Undo cat' : 'Cat (rejected)'}><CatIcon /></button>
        <button className="wake-action wake-info" onClick={onInfo} aria-label="Clip details"><span aria-hidden>i</span></button>
      </div>
    </li>
  )
}

interface InfoProps {
  apiBaseUrl: string
  id: string
  playing: string | null
  onPlay: (key: string, url: string) => void
  onClose: () => void
}

function ClipInfo({ apiBaseUrl, id, playing, onPlay, onClose }: InfoProps) {
  const [detail, setDetail] = useState<WakeReviewItem | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let live = true
    fetch(`${apiBaseUrl}/api/voice/wake/review/${id}`)
      .then(async (response) => { if (!response.ok) throw new Error(String(response.status)); return response.json() as Promise<WakeReviewItem> })
      .then((body) => { if (live) setDetail(body) })
      .catch(() => { if (live) setFailed(true) })
    return () => { live = false }
  }, [apiBaseUrl, id])
  const clipUrl = `${apiBaseUrl}/api/voice/wake/review/${id}/audio`
  const turnKey = `${id}#turn`
  return (
    <div className="detail-scrim" role="presentation" onClick={onClose}>
      <section className="detail-sheet wake-info-sheet" role="dialog" aria-modal="true" aria-label="Wake clip details" onClick={(event) => event.stopPropagation()} onKeyDown={(event) => { if (event.key === 'Escape') onClose() }}>
        <button className="close-detail" onClick={onClose} aria-label="Close">×</button>
        <p className="section-kicker">Wake clip</p>
        <h2>{detail ? formatWhen(detail.captured_at) : id}</h2>
        {detail?.reply && <p className="detail-time">Reply: “{detail.reply}”</p>}
        <div className="detail-actions">
          <button onClick={() => onPlay(id, clipUrl)}>{playing === id ? '■ Stop' : '▶ Wake clip'}</button>
          {detail?.has_session_audio && <button onClick={() => onPlay(turnKey, `${clipUrl}?turn=true`)}>{playing === turnKey ? '■ Stop' : '▶ Full turn'}</button>}
        </div>
        {failed ? <p className="connect-error">Couldn’t load the clip details.</p> : <pre className="wake-info-json">{detail ? JSON.stringify(detail, null, 2) : 'Loading…'}</pre>}
      </section>
    </div>
  )
}

function formatGb(bytes: number): string {
  const gb = bytes / 1024 ** 3
  return `${gb < 10 ? gb.toFixed(1) : Math.round(gb)} GB`
}

/** Pause / resume of the wake clip + voice turn recordings that feed review and
 * retraining, with disk use against the budget. Pausing works under privacy
 * mode; resuming needs it off. */
export function CollectionControl({ apiBaseUrl, refreshKey }: { apiBaseUrl: string; refreshKey: number }) {
  const [status, setStatus] = useState<CollectionStatus | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    fetch(`${apiBaseUrl}/api/voice/collection`)
      .then(async (response) => (response.ok ? (response.json() as Promise<CollectionStatus>) : null))
      .then((body) => { if (live && body?.wake && body.voice) setStatus(body) })
      .catch(() => undefined)
    return () => { live = false }
  }, [apiBaseUrl, refreshKey])

  if (!status) return null
  const stores = [status.wake, status.voice].filter((store) => store.enabled)
  if (stores.length === 0) return null
  const used = stores.reduce((sum, store) => sum + store.used_bytes, 0)
  const budget = stores.reduce((sum, store) => sum + store.max_bytes, 0)
  const oldest = stores.map((store) => store.oldest).filter((day): day is string => !!day).sort()[0]
  const since = oldest ? new Date(`${oldest}T00:00`).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' }) : null
  const warning = stores.some((store) => store.disk_low)
    ? 'Disk nearly full — not recording'
    : stores.some((store) => store.full) ? 'Judged clips fill the budget' : null

  const toggle = async () => {
    setBusy(true)
    try {
      const response = await fetch(`${apiBaseUrl}/api/voice/collection`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paused: !status.paused }),
      })
      if (response.status === 423) throw new Error('Privacy mode is on — unlock to resume.')
      if (!response.ok) throw new Error('Couldn’t change recording.')
      setStatus((await response.json()) as CollectionStatus)
      setError(null)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Couldn’t change recording.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={`debug-collection${status.paused ? ' is-paused' : ''}`} role="group" aria-label="Data collection">
      <p className="debug-collection-text">
        <strong>{status.paused ? '❚❚ Recording paused' : '● Recording'}</strong>
        <span>{formatGb(used)} of {formatGb(budget)}{since && ` · since ${since}`}</span>
        {(error ?? warning) && <span className="debug-collection-warning" role={error ? 'alert' : undefined}>{error ?? warning}</span>}
      </p>
      <button className="debug-collection-toggle" onClick={() => void toggle()} disabled={busy} aria-pressed={status.paused}>
        {status.paused ? 'Resume' : 'Pause'}
      </button>
    </div>
  )
}

export function DebugView({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [recent, setRecent] = useState<WakeReviewItem[]>([])
  const [queue, setQueue] = useState<WakeReviewItem[]>([])
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [playing, setPlaying] = useState<string | null>(null)
  const [info, setInfo] = useState<string | null>(null)
  const [filter, setFilter] = useState<WakeReviewFilter>('queue')
  const [counts, setCounts] = useState<Partial<Record<WakeReviewFilter, number>>>({})
  const [refreshes, setRefreshes] = useState(0)
  const shownFilter = useRef<WakeReviewFilter | null>(null)
  // Playback comes out of the speaker next to the mic, so it would trip the wake
  // word: suspend detection while a clip plays and briefly after.
  const [holdWake, setHoldWake] = useState(false)
  useEffect(() => {
    if (playing) { setHoldWake(true); return }
    const timer = setTimeout(() => setHoldWake(false), PLAYBACK_WAKE_HOLD_MS)
    return () => clearTimeout(timer)
  }, [playing])
  useSuppressVoice(playing !== null || holdWake)
  const judged = useRef(new Set<string>())
  const audio = useRef<HTMLAudioElement | null>(null)

  const refresh = useCallback(async () => {
    try {
      const response = await fetch(`${apiBaseUrl}/api/voice/wake/review?filter=${filter}`)
      const body: unknown = response.ok ? await response.json() : null
      if (!isWakeReviewSnapshot(body)) throw new Error('unavailable')
      setRecent(body.recent)
      // Judged clips stay put on a refresh of the same filter; a new filter starts clean.
      const same = shownFilter.current === filter
      shownFilter.current = filter
      setQueue((previous) => mergeQueue(same ? previous : [], body.queue, judged.current))
      setCounts(body.counts ?? {})
      setError(null)
    } catch {
      setError('Couldn’t load wake clips.')
    } finally {
      setLoaded(true)
    }
  }, [apiBaseUrl, filter])

  useEffect(() => { void refresh() }, [refresh])
  useEffect(() => () => { audio.current?.pause() }, [])

  const play = useCallback((key: string, url: string) => {
    audio.current?.pause()
    if (playing === key) { setPlaying(null); return }
    const element = new Audio(url)
    audio.current = element
    element.onended = () => setPlaying((current) => (current === key ? null : current))
    element.onerror = () => { setPlaying(null); setError('Couldn’t play that clip.') }
    setPlaying(key)
    void element.play().catch(() => setPlaying(null))
  }, [playing])

  const judge = useCallback(async (item: WakeReviewItem, label: HumanWakeLabel) => {
    const next = item.human_label === label ? null : label
    setBusy(item.id)
    try {
      const response = await fetch(`${apiBaseUrl}/api/voice/wake/review/${item.id}/label`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label: next }),
      })
      if (response.status === 423) throw new Error('Privacy mode is on — unlock to label clips.')
      if (!response.ok) throw new Error('Couldn’t save that label.')
      const updated = (await response.json()) as WakeReviewItem
      judged.current.add(item.id)
      const swap = (items: WakeReviewItem[]) => items.map((each) => (each.id === updated.id ? updated : each))
      setRecent(swap)
      setQueue(swap)
      setError(null)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Couldn’t save that label.')
    } finally {
      setBusy(null)
    }
  }, [apiBaseUrl])

  const row = (item: WakeReviewItem) => (
    <ClipRow
      key={item.id}
      item={item}
      playing={playing === item.id}
      busy={busy === item.id}
      onPlay={() => play(item.id, `${apiBaseUrl}/api/voice/wake/review/${item.id}/audio`)}
      onJudge={(label) => void judge(item, label)}
      onInfo={() => setInfo(item.id)}
    />
  )
  const current = FILTERS.find((each) => each.id === filter) ?? FILTERS[0]

  return (
    <section className="debug-view" aria-label="Wake word debug">
      <header className="debug-header">
        <h2>Wake word review</h2>
        {error && <p className="debug-error" role="alert">{error}</p>}
        <CollectionControl apiBaseUrl={apiBaseUrl} refreshKey={refreshes} />
        <button className="debug-refresh" onClick={() => { setRefreshes((n) => n + 1); void refresh() }}>Refresh</button>
      </header>
      <div className="debug-columns">
        <section className="debug-panel">
          <h3>Latest activations</h3>
          {loaded && recent.length === 0 ? <p className="debug-empty">No captured activations.</p> : <ul className="wake-clip-list">{recent.map(row)}</ul>}
        </section>
        <section className="debug-panel">
          <div className="debug-filters" role="group" aria-label="Show">
            {FILTERS.map((each) => (
              <button key={each.id} className="debug-filter" aria-pressed={filter === each.id} onClick={() => setFilter(each.id)}>
                {each.label}{counts[each.id] !== undefined && <span className="debug-count">{counts[each.id]}</span>}
              </button>
            ))}
          </div>
          {loaded && queue.length === 0 ? <p className="debug-empty">{current.empty}</p> : <ul className="wake-clip-list" key={filter}>{queue.map(row)}</ul>}
        </section>
      </div>
      {info && <ClipInfo apiBaseUrl={apiBaseUrl} id={info} playing={playing} onPlay={play} onClose={() => setInfo(null)} />}
    </section>
  )
}
