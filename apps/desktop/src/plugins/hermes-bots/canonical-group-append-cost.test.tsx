import { useStore } from '@nanostores/react'
import { act, cleanup, render, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import type { ComponentProps } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import type * as History from './canonical-group-history'
import { CanonicalGroupHistory } from './canonical-group-history'

// The history rows bind their labels through the plugin i18n; mock the SDK surface the component needs
// (the same surface canonical-group-render-cost.test.tsx uses) so the real rows and cache run here.
vi.mock('@hermes/plugin-sdk', async () => {
  const { pluginSdkMock, createGroupGateway } = await import('./group-test-utils')
  const gateway = createGroupGateway()
  const { en } = await import('@/i18n/en')
  const { CANONICAL_GROUP_LOCALES } = await import('./canonical-group-locales')

  return { ...await pluginSdkMock(gateway.host), atom, useValue: useStore,
    useQuery: (await import('@tanstack/react-query')).useQuery,
    useI18n: () => ({ t: en }),
    usePluginI18n: () => (key: string) => CANONICAL_GROUP_LOCALES.en[key.replace('canonical.', '') as keyof typeof CANONICAL_GROUP_LOCALES.en] ?? key,
    Button: (p: ComponentProps<'button'>) => <button {...p} />,
    Input: (p: ComponentProps<'input'>) => <input {...p} />,
    RowButton: (p: ComponentProps<'button'>) => <button type="button" {...p} />,
    host: gateway.host }
})

const binding = { connectionId: 'local', profile: 'team', roomId: 'busy', roomName: 'Room' } as never
const members = [
  { member_id: 'ops', profile: 'ops', handle: 'ops', display_name: 'Ops' },
  { member_id: 'builder', profile: 'builder', handle: 'builder', display_name: 'Builder' },
] as never

// Stable: the workspace memoizes its reply handler, so it is not part of the churn being measured.
const onReply = () => {}

function makeLog(count: number): History.CanonicalGroupEvent[] {
  return Array.from({ length: count }, (_, index) => ({
    seq: index + 1,
    event_id: `e${index + 1}`,
    kind: 'message.member',
    actor: { kind: 'member', id: index % 2 ? 'builder' : 'ops' },
    created_at: 1_700_000_000_000 + index,
    payload: { text: `message ${index + 1}` },
  }) as unknown as History.CanonicalGroupEvent)
}

function HistoryView({ events }: { events: History.CanonicalGroupEvent[] }) {
  // The workspace rebuilds the pause object on every render: its handlers close over live state, and a
  // keystroke re-renders the parent. A cached row must not care about that identity.
  const pause = { busy: false, stopping: false, maxContinues: 0, onContinue: () => {}, onStop: () => {} }

  return <CanonicalGroupHistory binding={binding} events={events} members={members} onReply={onReply} pause={pause as never} revision={0} />
}

const rowCount = (view: ReturnType<typeof render>) => (view.container.textContent?.match(/message \d+/g) ?? []).length

beforeEach(() => { vi.useRealTimers() })
afterEach(() => { cleanup() })

it('reuses rows when the parent re-renders with fresh handlers (typing)', async () => {
  const log = makeLog(2900)
  const view = render(<HistoryView events={log} />)
  await waitFor(() => expect(rowCount(view)).toBe(2900))

  const times: number[] = []
  for (let i = 0; i < 30; i++) {
    const started = performance.now()
    await act(async () => { view.rerender(<HistoryView events={log} />) })
    times.push(performance.now() - started)
  }
  times.sort((a, b) => a - b)
  const median = times[15]

  // Pins the typing-latency bound: a parent re-render (a keystroke) with fresh pause handlers must not
  // rebuild the transcript. The append test below is the O(rows) guard.
  expect(median).toBeLessThan(100)
  expect(times.reduce((sum, ms) => sum + ms, 0)).toBeLessThan(3000)
  expect(rowCount(view)).toBe(2900)
})

it('appends in O(new rows), not O(log)', async () => {
  const log = makeLog(2900)
  const view = render(<HistoryView events={log} />)
  await waitFor(() => expect(rowCount(view)).toBe(2900))

  let current = log
  const times: number[] = []

  for (let i = 0; i < 20; i++) {
    current = [...current, {
      seq: current.length + 1,
      event_id: `e${current.length + 1}`,
      kind: 'message.member',
      actor: { kind: 'member', id: 'ops' },
      created_at: 1_700_000_000_000 + current.length,
      payload: { text: `message ${current.length + 1}` },
    } as unknown as History.CanonicalGroupEvent]

    const started = performance.now()
    await act(async () => { view.rerender(<HistoryView events={current} />) })
    times.push(performance.now() - started)
  }

  // Pre-fix each append re-derived and rebuilt the whole 2900-row list (~1.7 s measured); one new
  // row should cost a few milliseconds.
  expect(Math.max(...times)).toBeLessThan(200)
  expect(rowCount(view)).toBe(2920)
})