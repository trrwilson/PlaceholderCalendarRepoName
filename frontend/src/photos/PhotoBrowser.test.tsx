import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { PhotoBrowser } from './PhotoBrowser'
import type { PhotoItem } from './types'

const photo = (id: string, hidden = false): PhotoItem => ({ id, name: `${id}.jpg`, width: 4, height: 3, taken_at: null, version: 'v1', bytes: 1, hidden })

afterEach(() => cleanup())

describe('PhotoBrowser', () => {
  it('opens on Hidden when anything is hidden and counts each filter', () => {
    render(<PhotoBrowser photos={[photo('a'), photo('b', true), photo('c')]} apiBaseUrl="" onClose={() => undefined} onSetHidden={async () => true} />)
    expect(screen.getByRole('tab', { name: 'Hidden 1' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tab', { name: 'Showing 2' })).toBeInTheDocument()
    expect(screen.getAllByRole('listitem')).toHaveLength(1)
    fireEvent.click(screen.getByRole('tab', { name: 'All 3' }))
    expect(screen.getAllByRole('listitem')).toHaveLength(3)
  })

  it('never toggles from the grid; the preview does, then reflects the pushed state', async () => {
    const onSetHidden = vi.fn(async () => true)
    const { rerender } = render(<PhotoBrowser photos={[photo('a'), photo('b')]} apiBaseUrl="" onClose={() => undefined} onSetHidden={onSetHidden} />)
    fireEvent.click(screen.getByRole('button', { name: 'a.jpg' }))
    expect(onSetHidden).not.toHaveBeenCalled()
    expect(screen.getByText('In the slideshow')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Hide from slideshow' }))
    expect(onSetHidden).toHaveBeenCalledWith('a', true)
    rerender(<PhotoBrowser photos={[photo('a', true), photo('b')]} apiBaseUrl="" onClose={() => undefined} onSetHidden={onSetHidden} />)
    expect(await screen.findByRole('button', { name: 'Show in slideshow' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Next photo' }))
    expect(screen.getByRole('img', { name: 'b.jpg' })).toBeInTheDocument()
  })

  it('says so when the backend refuses (privacy lock)', async () => {
    render(<PhotoBrowser photos={[photo('a')]} apiBaseUrl="" onClose={() => undefined} onSetHidden={async () => false} />)
    fireEvent.click(screen.getByRole('button', { name: 'a.jpg' }))
    fireEvent.click(screen.getByRole('button', { name: 'Hide from slideshow' }))
    expect(await screen.findByText(/Couldn't change that/)).toBeInTheDocument()
  })
})

describe('PhotoBrowser thumbnails', () => {
  it('loads the grid from thumbnails and the preview from the full image', () => {
    const { container } = render(<PhotoBrowser photos={[photo('a')]} apiBaseUrl="" onClose={() => undefined} onSetHidden={async () => true} />)
    expect(container.querySelector('.photo-browser-grid img')?.getAttribute('src')).toBe('/api/photos/a?v=v1&size=thumb')
    fireEvent.click(screen.getByRole('button', { name: 'a.jpg' }))
    expect(screen.getByRole('img', { name: 'a.jpg' }).getAttribute('src')).toBe('/api/photos/a?v=v1')
  })
})

describe('PhotoBrowser scroll', () => {
  it('returns to the grid where it was scrolled', () => {
    const { container } = render(<PhotoBrowser photos={[photo('a'), photo('b'), photo('c')]} apiBaseUrl="" onClose={() => undefined} onSetHidden={async () => true} />)
    const grid = () => container.querySelector('.photo-browser-grid') as HTMLElement
    grid().scrollTop = 640
    fireEvent.click(screen.getByRole('button', { name: 'c.jpg' }))
    expect(container.querySelector('.photo-browser-grid')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '‹ All photos' }))
    expect(grid().scrollTop).toBe(640)
  })
})
