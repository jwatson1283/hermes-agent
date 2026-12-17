/**
 * #154409: a transcript image the renderer has not decoded yet mounts in a
 * reserved 4:3 frame. A portrait image drew at full size past that frame and
 * over the text below it. A reload clears the decoded-size cache, so the
 * stored reply mounts cold.
 *
 * The set stresses the envelope: portrait and tall are taller than 4:3, square
 * is as wide as it is tall, and landscape is the control that fits it at
 * natural size. The second run repeats the set on a 380px column, where the
 * frame is capped by the column and its height drops below the preview-height
 * floor.
 */

import * as fs from 'node:fs'
import * as path from 'node:path'

import { expect, type Locator, test } from '@playwright/test'

import {
  coreAppEnv,
  createCoreSandbox,
  launchCoreApp,
  send,
  waitForInteractive,
  writeProviderHome
} from './harness'
import { startScriptedProvider } from './provider'

// The scripted provider keys a turn by a `U<n>-<id>` marker in the prompt.
const PROMPT = 'U1-imageframe'
const AFTER = 'A1-imageframe'

// Test 1 opens the gallery and reloads it, and took ~156 s against a 180 s
// per-test cap with retries disabled. This spec owns the heavy gallery, so it
// gets headroom; the lane itself stays retries: 0 and workers: 1.
test.setTimeout(240_000)

const IMAGES = {
  portrait: [600, 1200],
  landscape: [600, 300],
  tall: [1080, 1920],
  square: [800, 800]
} as const

const svg = ([width, height]: readonly [number, number]) =>
  `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><rect width="100%" height="100%" fill="#087d75"/></svg>`

interface FrameBox {
  downloadInside: boolean
  frameRatio: number
  frameWidth: number
  imageBottomGap: number
  imageRatio: number
  imageTopGap: number
}

async function measure(img: Locator): Promise<FrameBox> {
  const rects = await img.evaluate((element: HTMLImageElement) => {
    const frame = element.closest('[data-slot="aui_markdown-image"]')!.getBoundingClientRect()
    const image = element.getBoundingClientRect()
    return { frame, image }
  })

  // The download button is located by its accessible name, not by its position,
  // so adding another button cannot retarget this assertion.
  const download = await img
    .locator('xpath=ancestor::*[@data-slot="aui_zoomable-image"]')
    .getByRole('button', { name: 'Download image', exact: true })
    .evaluate(el => el.getBoundingClientRect())

  return {
    downloadInside:
      download.top >= rects.image.top &&
      download.bottom <= rects.image.bottom &&
      download.left >= rects.image.left &&
      download.right <= rects.image.right,
    frameRatio: rects.frame.width / rects.frame.height,
    frameWidth: rects.frame.width,
    imageBottomGap: rects.frame.bottom - rects.image.bottom,
    imageRatio: rects.image.width / rects.image.height,
    imageTopGap: rects.image.top - rects.frame.top
  }
}

function expectInside(box: FrameBox, name: string, width: number, height: number) {
  const where = `${name}: `
  expect(box.frameRatio, `${where}cold 4:3 frame`).toBeCloseTo(4 / 3, 1)
  expect(box.imageTopGap, `${where}top-aligned in frame`).toBeCloseTo(0, 0)
  expect(box.imageBottomGap, `${where}paints inside frame`).toBeGreaterThanOrEqual(-1)
  expect(box.imageRatio, `${where}keeps aspect ratio`).toBeCloseTo(width / height, 2)
  expect(box.downloadInside, `${where}download button on image`).toBe(true)
}

/**
 * Loads the scripted reply that carries every fixture image, reloads it, and
 * returns the cold (never decoded in this page) images. The caller owns the
 * app lifecycle through the returned handle.
 */
async function openColdGallery(viewport?: { width: number; height: number }) {
  const provider = await startScriptedProvider()
  const sandbox = createCoreSandbox('image-frame')

  const files = Object.entries(IMAGES).map(([name, size]) => {
    const file = path.join(sandbox.root, `${name}.svg`)
    fs.writeFileSync(file, svg(size))
    return { file, name, size }
  })

  writeProviderHome(sandbox.hermesHome, provider.url)
  const reply = `${files.map(f => `MEDIA:${f.file}`).join('\n\n')}\n\n${AFTER}`
  provider.script(PROMPT, [{ text: [reply] }])

  const { app, page } = await launchCoreApp(coreAppEnv(sandbox))
  if (viewport) {
    await page.setViewportSize(viewport)
  }

  try {
    await waitForInteractive(app, page)
    await send(page, PROMPT)
    await expect(page.getByText(AFTER)).toBeVisible()

    await page.reload()
    await waitForInteractive(app, page)
    const imgs = page.locator('[data-slot="aui_markdown-image"] img')
    await expect(imgs).toHaveCount(files.length)

    return {
      close: async () => {
        await app.close().catch(() => undefined)
        await provider.close()
        sandbox.cleanup()
      },
      files,
      imgs
    }
  } catch (error) {
    await app.close().catch(() => undefined)
    await provider.close()
    sandbox.cleanup()
    throw error
  }
}

test('cold image replies stay inside their reserved frames', async () => {
  const gallery = await openColdGallery()

  try {
    for (const [index, { name, size }] of gallery.files.entries()) {
      expectInside(await measure(gallery.imgs.nth(index)), name, size[0], size[1])
    }
  } finally {
    await gallery.close()
  }
})

test('cold images stay contained on a narrow column', async () => {
  const gallery = await openColdGallery({ width: 380, height: 800 })

  try {
    const frameWidth = (await measure(gallery.imgs.nth(0))).frameWidth
    expect(frameWidth, '380px column: the frame is capped by the column').toBeLessThan(400)

    for (const [index, { name, size }] of gallery.files.entries()) {
      expectInside(await measure(gallery.imgs.nth(index)), name, size[0], size[1])
    }
  } finally {
    await gallery.close()
  }
})