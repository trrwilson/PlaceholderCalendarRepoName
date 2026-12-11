import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { useVoiceSuppressed } from '../voice/suppression'
import { CollectionControl, DebugView, PLAYBACK_WAKE_HOLD_MS } from './DebugView'
import type { CollectionStatus, CollectionStoreStatus, WakeReviewItem } from './types'
import { mergeQueue } from './wakeReview'

const item = (id: string, extra: Partial<WakeReviewItem> = {}): WakeReviewItem => ({
  id,
  captured_at: '2026-12-04T11:51:30',
  score: 0.7,
  transcript: 'running errands in athleisure',
  reply: '',
  auto_label: 'unknown',
  signals: ['ok-with-request', 'no-wake-phrase'],
  human_label: null,
  gate_decision: 'accept',
  needs_review: true,
  has_session_audio: true,
  ...extra,
})

const ok = (body: unknown) => Promise.resolve({ ok: true, status: 200, json: async () => body } as Response)

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('mergeQueue', () => {
  it('keeps clips judged this visit at their place, drops others the server no longer lists', () => {
    const previous = [item('3'), item('2'), item('1')]
    const merged = mergeQueue(previous, [item('3')], new Set(['2']))
    expect(merged.map((each) => each.id)).toEqual(['3', '2'])
  })
})

describe('DebugView', () => {
  it('lists recent and queued clips, judges, keeps the verdict visible, and undoes', async () => {
    const queued = item('20261204-115130-211-070-fired-aa1')
    let serverQueue = [queued]
    const posts: unknown[] = []
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const { label } = JSON.parse(String(init.body)) as { label: string | null }
        posts.push(label)
        serverQueue = label ? [] : [queued]
        return ok({ ...queued, human_label: label, needs_review: !label })
      }
      if (url.includes('/api/voice/wake/review?')) return ok({ recent: [item('20261204-134917-499-068-fired-bb2', { transcript: '', auto_label: 'likely_false', signals: [] })], queue: serverQueue })
      return ok({})
    }))
    render(<DebugView apiBaseUrl="" />)

    const queue = (await screen.findByRole('button', { name: 'Needs review' })).closest('section') as HTMLElement
    expect(await within(queue).findByText('“running errands in athleisure”')).toBeTruthy()
    expect(within(queue).getByText('no wake phrase heard')).toBeTruthy()
    expect(screen.getByText('No speech transcribed')).toBeTruthy()

    fireEvent.click(within(queue).getByRole('button', { name: 'Reject: false wake' }))
    await waitFor(() => expect(within(queue).getByText('✕ Rejected')).toBeTruthy())
    expect(posts).toEqual(['false_wake'])

    // Still listed after a refresh even though the server no longer queues it.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(within(queue).getByRole('button', { name: 'Undo reject' })).toBeTruthy())

    fireEvent.click(within(queue).getByRole('button', { name: 'Undo reject' }))
    await waitFor(() => expect(within(queue).getByRole('button', { name: 'Reject: false wake' })).toBeTruthy())
    expect(posts).toEqual(['false_wake', null])
  })

  it('shows full metadata in the info sheet', async () => {
    const queued = item('20261204-115130-211-070-fired-aa1')
    vi.stubGlobal('fetch', vi.fn((url: string) => {
      if (url.includes('/api/voice/wake/review?')) return ok({ recent: [], queue: [queued] })
      return ok({ ...queued, sidecar: { gate: { decision: 'accept' } }, session: { outcome: 'ok' } })
    }))
    render(<DebugView apiBaseUrl="" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Clip details' }))
    const sheet = await screen.findByRole('dialog', { name: 'Wake clip details' })
    await waitFor(() => expect(within(sheet).getByText(/"outcome": "ok"/)).toBeTruthy())
    expect(within(sheet).getByRole('button', { name: '▶ Full turn' })).toBeTruthy()
  })

  it('switches the list by filter, with counts, and starts each filter clean', async () => {
    const urls: string[] = []
    vi.stubGlobal('fetch', vi.fn((url: string) => {
      urls.push(url)
      const filter = new URL(url, 'http://x').searchParams.get('filter')
      const list = filter === 'likely_true' ? [item('t1', { transcript: 'Mission Control, set a timer', auto_label: 'likely_true', signals: [] })] : [item('q1')]
      return ok({ recent: [], queue: list, filter, counts: { queue: 1, likely_true: 82 } })
    }))
    render(<DebugView apiBaseUrl="" />)
    expect(await screen.findByText('“running errands in athleisure”')).toBeTruthy()
    const likely = screen.getByRole('button', { name: 'Likely real 82' })
    fireEvent.click(likely)
    expect(await screen.findByText('“Mission Control, set a timer”')).toBeTruthy()
    expect(screen.queryByText('“running errands in athleisure”')).toBeNull()
    expect(likely.getAttribute('aria-pressed')).toBe('true')
    expect(urls[urls.length - 1]).toBe('/api/voice/wake/review?filter=likely_true')
  })

  it('suspends wake detection while a clip plays and briefly after', async () => {
    let clip: { onended: (() => void) | null } | null = null
    vi.stubGlobal('Audio', class {
      onended: (() => void) | null = null
      onerror: (() => void) | null = null
      constructor() { clip = this } // eslint-disable-line @typescript-eslint/no-this-alias
      play() { return Promise.resolve() }
      pause() {}
    })
    vi.stubGlobal('fetch', vi.fn(() => ok({ recent: [], queue: [item('a1')] })))
    function Probe() { return <span data-testid="suppressed">{String(useVoiceSuppressed())}</span> }
    render(<><DebugView apiBaseUrl="" /><Probe /></>)
    const flag = () => screen.getByTestId('suppressed').textContent
    expect(flag()).toBe('false')
    fireEvent.click(await screen.findByRole('button', { name: 'Play clip' }))
    await waitFor(() => expect(flag()).toBe('true'))
    vi.useFakeTimers()
    try {
      act(() => clip?.onended?.())
      expect(flag()).toBe('true')
      act(() => { vi.advanceTimersByTime(PLAYBACK_WAKE_HOLD_MS) })
      expect(flag()).toBe('false')
    } finally {
      vi.useRealTimers()
    }
  })

  it('says why a label could not be saved while privacy mode is on', async () => {
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => init?.method === 'POST'
      ? Promise.resolve({ ok: false, status: 423, json: async () => ({}) } as Response)
      : ok({ recent: [], queue: [item('a1')] })))
    render(<DebugView apiBaseUrl="" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Accept: real wake' }))
    expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'Privacy mode is on — unlock to label clips.')
  })
})

describe('CollectionControl', () => {
  const GB = 1024 ** 3
  const store = (extra: Partial<CollectionStoreStatus> = {}): CollectionStoreStatus => ({
    enabled: true, used_bytes: GB / 2, max_bytes: 20 * GB, oldest: '2026-12-02', full: false, disk_low: false, ...extra,
  })
  const status = (paused: boolean, extra: Partial<CollectionStoreStatus> = {}): CollectionStatus => ({
    paused, changed_at: null, wake: store(extra), voice: store({ oldest: '2026-12-05' }),
  })

  it('shows usage against the budget and pauses / resumes', async () => {
    const puts: unknown[] = []
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === 'PUT') {
        const { paused } = JSON.parse(String(init.body)) as { paused: boolean }
        puts.push(paused)
        return ok(status(paused))
      }
      return ok(status(false))
    }))
    render(<CollectionControl apiBaseUrl="" refreshKey={0} />)

    expect(await screen.findByText('● Recording')).toBeTruthy()
    expect(screen.getByText(/1\.0 GB of 40 GB · since Dec 2, 2026/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
    expect(await screen.findByText('❚❚ Recording paused')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Resume' }))
    await screen.findByText('● Recording')
    expect(puts).toEqual([true, false])
  })

  it('explains a refused resume under privacy mode and flags a low disk', async () => {
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => (
      init?.method === 'PUT'
        ? Promise.resolve({ ok: false, status: 423, json: async () => ({}) } as Response)
        : ok(status(true, { disk_low: true }))
    )))
    render(<CollectionControl apiBaseUrl="" refreshKey={0} />)

    expect(await screen.findByText('Disk nearly full — not recording')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Resume' }))
    expect((await screen.findByRole('alert')).textContent).toContain('unlock to resume')
    expect(screen.getByText('❚❚ Recording paused')).toBeTruthy()
  })

  it('renders nothing when neither capture is enabled', async () => {
    const fetch = vi.fn(() => ok({ ...status(false), wake: store({ enabled: false }), voice: store({ enabled: false }) }))
    vi.stubGlobal('fetch', fetch)
    const { container } = render(<CollectionControl apiBaseUrl="" refreshKey={0} />)
    await waitFor(() => expect(fetch).toHaveBeenCalled())
    expect(container.innerHTML).toBe('')
  })
})
