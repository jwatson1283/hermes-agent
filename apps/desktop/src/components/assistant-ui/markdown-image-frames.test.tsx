import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { MarkdownImage } from '@/components/assistant-ui/markdown-text'
import { $connection } from '@/store/session'

// #154409: a cold transcript image mounts in a reserved 4:3 frame while the
// decoder has not measured it yet. The image must be contained by that frame,
// never painted at natural size over the text below it.
//
// The mechanism is a chain of definite heights: the frame span is `relative`
// with an inline aspect-ratio and width, the zoom container is absolutely
// positioned with `h-full`, the click target is `flex h-full items-start`, and
// the image is `max-h-full max-w-full`. A percentage height resolves against a
// parent whose height is `auto` as `none`, so dropping any link (the `h-full`
// on the button especially) makes the image render at its natural size. These
// tests pin the chain and the frame geometry at PR time; the pixel containment
// itself is asserted by apps/desktop/e2e/core/transcript-image-frame.spec.ts.

const data = 'data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800"/>'
let reads: Array<{ resolve: (value: string) => void; reject: (error: Error) => void }>
const read = vi.fn(() => new Promise<string>((resolve, reject) => reads.push({ resolve, reject })))

beforeEach(() => {
  reads = []
  read.mockClear()
  vi.stubGlobal('hermesDesktop', {
    readFileDataUrl: read,
    api: vi.fn(() => read().then(dataUrl => ({ dataUrl })))
  })
  $connection.set({ connectionId: 'frames-local', mode: 'local', profile: 'a' } as never)
})

afterEach(() => {
  cleanup()
  $connection.set(null)
  vi.unstubAllGlobals()
})

const CASES = [
  { label: 'portrait', width: 600, height: 1200 },
  { label: 'tall', width: 1080, height: 1920 },
  { label: 'square', width: 800, height: 800 },
  { label: 'landscape', width: 600, height: 300 }
] as const

function frameOf(container: HTMLElement) {
  return container.querySelector<HTMLElement>('[data-slot="aui_markdown-image"]')!
}

function chainOf(container: HTMLElement) {
  const frame = frameOf(container)
  const containerEl = frame.querySelector<HTMLElement>('[data-slot="aui_zoomable-image"]')!
  const button = containerEl.querySelector('button')!
  const img = containerEl.querySelector('img')!
  return { button, containerEl, frame, img }
}

async function decode(container: HTMLElement, width: number, height: number) {
  await act(async () => reads.shift()!.resolve(data))
  const img = chainOf(container).img
  Object.defineProperties(img, { naturalWidth: { value: width }, naturalHeight: { value: height } })
  fireEvent.load(img)
}

describe('cold transcript image frames (#154409)', () => {
  it.each(CASES)('reserves a 4:3 frame and keeps the containment chain intact for $label', async ({
    label,
    width,
    height
  }) => {
    // A unique path per row: the media dimension cache is global, and a warm
    // mount must not silently turn this cold case into a measured one.
    const path = `/frames/${label}-${width}x${height}.svg?${Math.random()}`
    const view = render(<MarkdownImage alt="containment" src={path} />)

    // Capture the reserved envelope before the decoder answers: this is the
    // cold state the bug lives in.
    const coldFrame = frameOf(view.container)
    const coldRatio = coldFrame.style.aspectRatio
    const coldWidth = coldFrame.style.width
    expect(parseFloat(coldRatio)).toBeCloseTo(4 / 3, 6)
    expect(coldWidth).toContain('var(--image-preview-max-width)')
    expect(coldWidth).toContain('100%')

    await decode(view.container, width, height)

    const { button, containerEl, frame, img } = chainOf(view.container)

    // The chain, top down: relatively positioned frame -> absolutely positioned
    // full-height container -> full-height, top-aligned click target -> image
    // bounded by both axes. Every link has to survive a future refactor.
    expect(frame.className).toContain('relative')
    expect(containerEl.className).toContain('absolute')
    expect(containerEl.className).toContain('h-full')
    // `w-fit` makes the container hug the image, so the download button and
    // shadow sit on the picture rather than on a letterbox. It is the one
    // link in the chain a geometry assertion cannot see: dropping it leaves
    // every other class and the frame size unchanged.
    expect(containerEl.className).toContain('w-fit')
    expect(button.className).toContain('flex')
    expect(button.className).toContain('h-full')
    expect(button.className).toContain('items-start')
    expect(button.className).not.toMatch(/\bblock\b/)
    expect(img.className).toContain('max-h-full')
    expect(img.className).toContain('max-w-full')

    // Decoding must not resize the frame: the cold envelope is reserved for
    // the mounted lifetime, and the image is fitted inside it.
    expect(frame.style.aspectRatio).toBe(coldRatio)
    expect(frame.style.width).toBe(coldWidth)
    expect(img.className).toContain('max-h-full')
    expect(button.className).toContain('h-full')
    expect(img.naturalWidth).toBe(width)
    expect(img.naturalHeight).toBe(height)
  })

  it('switches to the measured ratio on the next mount, so frame and image agree', async () => {
    const path = `/frames/warm-600x1200.svg?${Math.random()}`
    const first = render(<MarkdownImage alt="warm" src={path} />)
    await decode(first.container, 600, 1200)
    first.unmount()

    const warm = render(<MarkdownImage alt="warm" src={path} />)
    // The warm mount re-reads the source through the same path, but its frame
    // is pinned by the dimensions the first mount resolved and remembered, so
    // that pending read is not what shapes the envelope.
    const pending = reads.shift()
    if (pending) {
      await act(async () => pending.resolve(data))
    }

    const { button, containerEl, frame, img } = chainOf(warm.container)

    // Warm mount: the frame takes the image's own 1:2 ratio and its measured
    // width, so containment cannot need a letterbox.
    expect(parseFloat(frame.style.aspectRatio)).toBeCloseTo(0.5, 6)
    expect(frame.style.width).toContain('600px')
    expect(img.className).toContain('max-h-full')
    // The same definite-height chain holds on the warm path.
    expect(containerEl.className).toContain('w-fit')
    expect(button.className).toContain('flex')
    expect(button.className).toContain('h-full')
    expect(button.className).toContain('items-start')
    expect(frame.className).toContain('relative')
  })

  it('collapses to a text line with no frame when the source is broken', async () => {
    const path = `/frames/broken.svg?${Math.random()}`
    const view = render(<MarkdownImage alt="broken" src={path} />)

    await act(async () => reads.shift()!.resolve(data))
    const img = chainOf(view.container).img
    fireEvent.error(img)

    // No frame, no click target, no reserved space: the failed source renders
    // its one-line note. A frame here would reserve a 4:3 box for nothing.
    expect(view.container.querySelector('img')).toBeNull()
    expect(view.container.querySelector('[data-slot="aui_zoomable-image"]')).toBeNull()
    expect(view.container.textContent).toMatch(/Open image/i)
  })
})
