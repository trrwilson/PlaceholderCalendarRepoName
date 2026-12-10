import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent } from 'react'

import { resolveCaption } from './captionLayout'
import type { PhotoItem } from './types'
import { photoUrl } from './usePhotoStream'

type Filter = 'shown' | 'hidden' | 'all'
const SWIPE_PX = 40

/**
 * Every cached photo, for choosing what the slideshow skips. A grid of
 * thumbnails filtered Showing / Hidden / All; hidden ones are dimmed with an
 * eye-slash badge. Tapping a thumbnail opens a large preview — the grid itself
 * never toggles, so a stray tap at arm's length changes nothing. The preview
 * steps (swipe or arrows) through the list as it was when it opened, so
 * unhiding from the Hidden filter doesn't yank the photo away mid-look.
 *
 * Hide/show is a kiosk-local override (`onSetHidden`); the source folder is
 * never touched. State comes back on the pushed snapshot, not optimistically.
 */
export function PhotoBrowser({ photos, apiBaseUrl, onClose, onSetHidden }: { photos: PhotoItem[]; apiBaseUrl: string; onClose: () => void; onSetHidden: (id: string, hidden: boolean) => Promise<boolean> }) {
  const hiddenCount = photos.filter((p) => p.hidden).length
  const [filter, setFilter] = useState<Filter>(() => (hiddenCount > 0 ? 'hidden' : 'all'))
  const [preview, setPreview] = useState<{ ids: string[]; id: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const start = useRef<{ x: number; y: number } | null>(null)
  // The grid unmounts behind the preview; coming back restores where it was
  // scrolled to, then nudges the last-previewed photo into view (it may have
  // been stepped to from the preview).
  const grid = useRef<HTMLUListElement | null>(null)
  const gridScroll = useRef(0)
  const lastPreviewed = useRef<string | null>(null)
  const openPreview = (ids: string[], id: string) => {
    gridScroll.current = grid.current?.scrollTop ?? 0
    setPreview({ ids, id })
    setFailed(false)
  }
  const closePreview = () => {
    lastPreviewed.current = preview?.id ?? null
    setPreview(null)
  }
  useLayoutEffect(() => {
    const element = grid.current
    if (preview || !element) return
    element.scrollTop = gridScroll.current
    const id = lastPreviewed.current
    lastPreviewed.current = null
    if (id) element.querySelector(`[data-photo-id="${CSS.escape(id)}"]`)?.scrollIntoView?.({ block: 'nearest' })
  }, [preview])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (preview) closePreview()
      else onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onClose, preview])

  const byId = new Map(photos.map((p) => [p.id, p]))
  const listed = photos.filter((p) => (filter === 'all' ? true : filter === 'hidden' ? p.hidden : !p.hidden))
  const counts: Record<Filter, number> = { shown: photos.length - hiddenCount, hidden: hiddenCount, all: photos.length }

  const current = preview ? byId.get(preview.id) ?? null : null
  // Steps skip photos that left the cache since the preview opened.
  const live = preview ? preview.ids.filter((id) => byId.has(id)) : []
  const step = (delta: number) => {
    if (!preview || live.length < 2) return
    const at = Math.max(0, live.indexOf(preview.id))
    setPreview({ ...preview, id: live[(at + delta + live.length) % live.length] })
    setFailed(false)
  }
  const toggle = async () => {
    if (!current || busy) return
    setBusy(true)
    setFailed(!(await onSetHidden(current.id, !current.hidden)))
    setBusy(false)
  }
  const onPointerDown = (event: PointerEvent<HTMLElement>) => {
    start.current = { x: event.clientX, y: event.clientY }
  }
  const onPointerUp = (event: PointerEvent<HTMLElement>) => {
    const origin = start.current
    start.current = null
    if (!origin) return
    const dx = event.clientX - origin.x
    if (Math.abs(dx) >= SWIPE_PX && Math.abs(dx) > Math.abs(event.clientY - origin.y)) step(dx < 0 ? 1 : -1)
  }

  return (
    <div className="clip-modal-scrim" role="presentation" onClick={onClose}>
      <section className="clip-modal photo-browser" role="dialog" aria-modal="true" aria-label="All photos" onClick={(event) => event.stopPropagation()}>
        <button className="close-detail" onClick={onClose} aria-label="Close all photos">×</button>
        {current && preview ? (
          <div className="photo-browser-preview">
            <div className="photo-browser-stage" onPointerDown={onPointerDown} onPointerUp={onPointerUp} onPointerCancel={() => (start.current = null)}>
              <img src={photoUrl(apiBaseUrl, current.id, current.version)} alt={resolveCaption(current)?.text ?? current.name} draggable={false} className={current.hidden ? 'is-hidden' : ''} />
              {current.hidden && <span className="photo-hidden-badge photo-hidden-badge-large" aria-hidden="true"><EyeSlash /></span>}
            </div>
            <div className="photo-browser-bar">
              <button className="quiet-action" onClick={closePreview}>‹ All photos</button>
              <span className="photo-browser-status">{current.hidden ? 'Hidden from the slideshow' : 'In the slideshow'}{failed && <em> · Couldn't change that — try again</em>}</span>
              {live.length > 1 && <button className="quiet-action" onClick={() => step(-1)} aria-label="Previous photo">‹</button>}
              {live.length > 1 && <button className="quiet-action" onClick={() => step(1)} aria-label="Next photo">›</button>}
              <button className={current.hidden ? '' : 'quiet-action'} onClick={() => void toggle()} disabled={busy}>{current.hidden ? 'Show in slideshow' : 'Hide from slideshow'}</button>
            </div>
          </div>
        ) : (
          <>
            <div className="photo-browser-head">
              <p className="section-kicker">All photos</p>
              <div className="photo-browser-filters" role="tablist" aria-label="Filter photos">
                {(['shown', 'hidden', 'all'] as const).map((key) => (
                  <button key={key} role="tab" aria-selected={filter === key} className={filter === key ? 'is-active' : ''} onClick={() => setFilter(key)}>
                    {key === 'shown' ? 'Showing' : key === 'hidden' ? 'Hidden' : 'All'} <span>{counts[key]}</span>
                  </button>
                ))}
              </div>
            </div>
            {listed.length === 0 ? (
              <p className="photo-browser-empty">{filter === 'hidden' ? 'No hidden photos. Hide one from its details on Home.' : 'No photos here.'}</p>
            ) : (
              <ul className="photo-browser-grid" ref={grid}>
                {listed.map((photo) => (
                  <li key={photo.id} data-photo-id={photo.id}>
                    <button className={photo.hidden ? 'is-hidden' : ''} onClick={() => openPreview(listed.map((p) => p.id), photo.id)} aria-label={`${resolveCaption(photo)?.text ?? photo.name}${photo.hidden ? ' (hidden)' : ''}`}>
                      <img src={photoUrl(apiBaseUrl, photo.id, photo.version, true)} alt="" loading="lazy" decoding="async" draggable={false} />
                      {photo.hidden && <span className="photo-hidden-badge" aria-hidden="true"><EyeSlash /></span>}
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>
    </div>
  )
}

function EyeSlash() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" />
      <circle cx="12" cy="12" r="3" />
      <path d="M3 3l18 18" />
    </svg>
  )
}
