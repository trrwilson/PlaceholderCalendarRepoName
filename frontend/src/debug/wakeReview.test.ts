import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { WAKE_REVIEW_PROBE_MS, useWakeReviewAvailable } from './wakeReview'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('useWakeReviewAvailable', () => {
  it('shows the tab once a backend that was restarting at load comes up', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn()
      .mockRejectedValueOnce(new TypeError('connection refused'))
      .mockResolvedValue({ ok: true, json: async () => ({ recent: [], queue: [] }) })
    vi.stubGlobal('fetch', fetchMock)

    const { result } = renderHook(() => useWakeReviewAvailable(''))
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(result.current).toBe(false)

    await act(async () => { await vi.advanceTimersByTimeAsync(WAKE_REVIEW_PROBE_MS) })
    expect(result.current).toBe(true)
  })
})
