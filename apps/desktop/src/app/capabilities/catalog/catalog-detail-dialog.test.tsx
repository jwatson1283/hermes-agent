import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { DialogTitle } from '@/components/ui/dialog'

import { type CatalogEntry, parseCatalog } from './catalog-data'
import { CatalogDetail } from './catalog-detail'
import { CatalogDetailDialog } from './catalog-detail-dialog'

const entry = { id: 'plugins:demo', name: 'demo' } as CatalogEntry

const localizedEntry = parseCatalog(
  'plugins',
  [
    {
      id: 'plugins:demo',
      name: 'Ship a report',
      description: 'Draft, review, and publish a report.',
      identifier: 'demo',
      source: 'official',
      author: '',
      repo: '',
      sha: '',
      subdir: '',
      version: '',
      requiresHermes: '',
      category: 'workflow',
      categoryLabel: 'Workflow',
      tags: [],
      platforms: [],
      requirements: [],
      tools: [],
      hooks: [],
      overview: '',
      imageUrl: null,
      sourceUrl: null,
      docsUrl: null,
      i18n: { ru: { name: 'Отчёт', description: 'Подготовьте и опубликуйте отчёт.' } }
    }
  ],
  'ru'
)[0]

afterEach(cleanup)

const renderDialog = (onOpenChange = vi.fn()) =>
  render(
    <CatalogDetailDialog onOpenChange={onOpenChange} onSelect={() => {}} open order={[entry]} selectedId={entry.id}>
      <DialogTitle>demo</DialogTitle>
    </CatalogDetailDialog>
  )

it('keeps the close X on a fixed high-contrast disc over any artwork', () => {
  renderDialog()

  const close = screen.getByRole<HTMLButtonElement>('button', { name: 'Close' })

  // Portal controls give every page button a 3px radius; this disc opts back into the circle.
  expect(close.hasAttribute('data-catalog-detail-close')).toBe(true)

  // White ink on the fixed dark disc is 8:1 or better over light or dark art, in either theme; the
  // ring keeps its edge visible when the art behind it is near-black.
  expect(close.className).toContain('bg-black/70')
  expect(close.className).toContain('text-white')
  expect(close.className).toContain('ring-white/35')
  expect(close.className).toContain('rounded-full')
})

it('closes through the dialog root', () => {
  const onOpenChange = vi.fn()
  renderDialog(onOpenChange)

  fireEvent.click(screen.getByRole('button', { name: 'Close' }))

  expect(onOpenChange).toHaveBeenCalledWith(false)
})

it('reveals the English text behind a translated description instead of hiding it', () => {
  expect(localizedEntry.locale).toBe('ru')

  render(
    <CatalogDetailDialog onOpenChange={() => {}} onSelect={() => {}} open order={[localizedEntry]} selectedId={localizedEntry.id}>
      <DialogTitle>demo</DialogTitle>
      <CatalogDetail dialog entry={localizedEntry} kind="plugins" related={[]} />
    </CatalogDetailDialog>
  )

  const summary = screen.getByText('English')
  const details = summary.closest('details')

  expect(details?.hasAttribute('open')).toBe(false)

  fireEvent.click(summary)

  expect(details?.hasAttribute('open')).toBe(true)
  expect(screen.getByText(/Draft, review, and publish a report/)).toBeTruthy()
  expect(screen.getByText('Ship a report')).toBeTruthy()
})

it('shows no English disclosure when the card is already English', () => {
  render(
    <CatalogDetailDialog onOpenChange={() => {}} onSelect={() => {}} open order={[localizedEntry]} selectedId={localizedEntry.id}>
      <CatalogDetail dialog entry={{ ...localizedEntry, locale: 'en' }} kind="plugins" related={[]} />
    </CatalogDetailDialog>
  )

  expect(screen.queryByText('English')).toBeNull()
})

it('returns focus to the visible trigger, not a hidden duplicate of the same entry', async () => {
  function Harness() {
    const [open, setOpen] = useState(false)

    return (
      <>
        <div data-entry-id="plugins:demo">
          <div hidden>
            <button aria-haspopup="dialog" type="button">
              hidden copy
            </button>
          </div>
          <button aria-haspopup="dialog" onClick={() => setOpen(true)} type="button">
            visible copy
          </button>
        </div>
        <CatalogDetailDialog
          onOpenChange={setOpen}
          onSelect={() => {}}
          open={open}
          order={[entry]}
          selectedId={entry.id}
        >
          <DialogTitle>demo</DialogTitle>
        </CatalogDetailDialog>
      </>
    )
  }

  const { container } = render(<Harness />)

  // Radix marks the page outside the modal aria-hidden, so a role query cannot reach it; the DOM
  // query picks the visible duplicate the way the dialog's own focus restore must.
  const visible = [
    ...container.querySelectorAll<HTMLButtonElement>('[data-entry-id="plugins:demo"] [aria-haspopup="dialog"]')
  ].find(element => !element.closest('[hidden]'))!

  visible.focus()
  fireEvent.click(visible)
  await screen.findByRole('dialog')

  fireEvent.click(screen.getByRole('button', { name: 'Close' }))

  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await waitFor(() => expect(visible.ownerDocument.activeElement).toBe(visible))
})
