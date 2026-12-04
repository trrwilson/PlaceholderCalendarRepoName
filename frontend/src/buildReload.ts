// Picks up a redeploy without anyone touching the wall. The kiosk serves a
// static production build (no dev-server hot reload), so after
// scripts/restart-dev.ps1 swaps in a new build the open page would keep running
// the old one forever. Instead it polls /version.json and reloads once the build
// id there differs from its own — but only after the screen has gone untouched
// for a while, so a reload never yanks a view out from under someone mid-tap.
// All durable state is server-side; a reload loses only view state.

const POLL_MS = 60_000
const IDLE_MS = 60_000

export interface BuildReloadDeps {
  currentId: string
  fetchId: () => Promise<string | null>
  reload: () => void
  now?: () => number
}

/** One poll: returns true when it triggered a reload. */
export async function checkForNewBuild(deps: BuildReloadDeps, lastInteractionAt: number): Promise<boolean> {
  const latest = await deps.fetchId().catch(() => null)
  if (!latest || latest === deps.currentId) return false
  const now = (deps.now ?? Date.now)()
  if (now - lastInteractionAt < IDLE_MS) return false
  deps.reload()
  return true
}

async function fetchDeployedId(): Promise<string | null> {
  const response = await fetch('/version.json', { cache: 'no-store' })
  if (!response.ok) return null
  const body = (await response.json()) as { build_id?: unknown }
  return typeof body.build_id === 'string' ? body.build_id : null
}

/** Start polling. Production builds only — the dev server has its own hot reload. */
export function startBuildReload(): void {
  let lastInteractionAt = Date.now()
  window.addEventListener('pointerdown', () => { lastInteractionAt = Date.now() }, { capture: true, passive: true })
  const deps: BuildReloadDeps = {
    currentId: __BUILD_ID__,
    fetchId: fetchDeployedId,
    reload: () => window.location.reload(),
  }
  window.setInterval(() => { void checkForNewBuild(deps, lastInteractionAt) }, POLL_MS)
}
