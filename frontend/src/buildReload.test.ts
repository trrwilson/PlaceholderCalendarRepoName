import { describe, expect, it, vi } from 'vitest'
import { checkForNewBuild } from './buildReload'

function deps(latest: string | null | Error, now = 1_000_000) {
  return {
    currentId: 'build-a',
    fetchId: vi.fn(() => (latest instanceof Error ? Promise.reject(latest) : Promise.resolve(latest))),
    reload: vi.fn(),
    now: () => now,
  }
}

describe('checkForNewBuild', () => {
  it('reloads when a different build is deployed and the screen is idle', async () => {
    const d = deps('build-b')
    expect(await checkForNewBuild(d, 0)).toBe(true)
    expect(d.reload).toHaveBeenCalledOnce()
  })

  it('stays put on the same build', async () => {
    const d = deps('build-a')
    expect(await checkForNewBuild(d, 0)).toBe(false)
    expect(d.reload).not.toHaveBeenCalled()
  })

  it('waits while someone touched the screen in the last minute', async () => {
    const d = deps('build-b', 1_000_000)
    expect(await checkForNewBuild(d, 1_000_000 - 5_000)).toBe(false)
    expect(d.reload).not.toHaveBeenCalled()
  })

  it('ignores a missing or unreachable version file', async () => {
    for (const latest of [null, new Error('offline')]) {
      const d = deps(latest)
      expect(await checkForNewBuild(d, 0)).toBe(false)
      expect(d.reload).not.toHaveBeenCalled()
    }
  })
})
