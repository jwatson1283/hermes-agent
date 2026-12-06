import { describe, expect, it } from 'vitest'

import { graftRefreshedTailOntoBackfill } from '@/app/chat/transcript-backfill'
import {
  preserveLocalPendingTurnMessages,
  reconcileResumeMessages
} from '@/app/session/hooks/use-session-actions/utils'
import {
  type ChatMessage,
  type ChatMessagePart,
  preserveLocalAssistantErrors,
  preserveLocalSystemNotices,
  stripPendingClarifyProjectionForCache,
  toChatMessages
} from '@/lib/chat-messages'
import type { SessionMessage } from '@/types/hermes'

const row = (rowId: number, role: ChatMessage['role']): ChatMessage => ({
  id: `stored-${rowId}`,
  rowId,
  role,
  parts: [{ type: 'text', text: `Answer or prompt ${rowId}` }]
})

const question = (toolName: string, result: unknown): ChatMessage => ({
  id: `synthetic-${toolName}`,
  role: 'assistant',
  pending: false,
  parts: [
    {
      type: 'tool-call',
      toolCallId: `request-${toolName}`,
      toolName,
      args: { questions: [{ question: 'Switch to:', choices: ['On', 'Off'] }] },
      ...(result !== undefined ? { result } : { completedAt: 31 })
    }
  ]
})

const history = () => ({
  previous: [row(10, 'user'), row(30, 'assistant')],
  // An overlap with a previously unheld row takes the stored-id merge path.
  fresh: [row(20, 'assistant'), row(30, 'assistant'), row(40, 'user'), row(50, 'assistant')]
})

describe('settled tool rows in an overlapping transcript refresh', () => {
  it('keeps historical cards beside their durable anchor without losing results or backend rows', () => {
    const results = [
      { outcome: 'cancelled', responses: [{ question: 'Switch to:', status: 'unanswered', user_response: null }] },
      { responses: [{ question: 'Switch to:', status: 'answered', user_response: 'On' }] },
      undefined, // A lost completion sealed at turn settle is also history.
      null,
      false,
      0,
      ''
    ]

    for (const result of results) {
      const { previous, fresh } = history()
      // The connection-request sibling uses the same synthetic tool-only shape.
      const cards = ['clarify', 'setup_mcp'].map(name => question(name, result))
      const window = [...previous, ...cards]
      const cached = stripPendingClarifyProjectionForCache(window)
      const historicalCards = cached.slice(previous.length)
      expect(historicalCards).toEqual(cards)

      if (result !== undefined) {
        expect(cached).toBe(window)
      }

      // A separate durable occurrence must survive even with identical question text.
      const backendCard = { ...question('clarify', result), id: 'stored-question', rowId: 20 }
      fresh[0] = backendCard

      const merged = graftRefreshedTailOntoBackfill(fresh, cached)
      const expected = [previous[0], ...fresh.slice(0, 2), ...historicalCards, ...fresh.slice(2)]

      expect(merged).toEqual(expected)
      expected.forEach((message, index) => expect(merged[index]).toBe(message))
      // Another overlapping page can fill a gap after the original anchor.
      // Historical cards must not start travelling with the next durable row.
      const overlapping = [row(15, 'assistant'), ...fresh.slice(0, 2), row(35, 'assistant'), ...fresh.slice(2)]
      const repeated = graftRefreshedTailOntoBackfill(overlapping, merged)
      expect(repeated).toEqual([previous[0], ...overlapping.slice(0, 3), ...historicalCards, ...overlapping.slice(3)])
      expect(cached).toEqual([...previous, ...historicalCards])
    }
  })

  it('leaves active or unbound content at the live tail and preserves authoritative no-op results', () => {
    const { previous, fresh } = history()
    const settled = question('clarify', { response: 'On' })

    const open = {
      ...settled,
      parts: settled.parts.map(part => {
        if (part.type !== 'tool-call') {
          return part
        }

        const { completedAt: _at, result: _result, ...unsettled } = part

        return unsettled
      })
    }

    const text: ChatMessagePart = { type: 'text', text: 'An answer not yet bound to history' }

    const candidates: ChatMessage[] = [
      { ...settled, interim: true },
      { ...settled, error: 'Incomplete turn' },
      { ...settled, durableComplete: false },
      { ...settled, persistedTurn: { complete: false, row_ids: [] } },
      open,
      { ...settled, parts: [text] },
      { ...settled, parts: [...settled.parts, text] },
      { ...settled, parts: [...settled.parts, ...open.parts] },
      { ...settled, parts: settled.parts.map(part => ({ ...part, sourceRowId: 60 })) },
      { ...settled, role: 'user' },
      { ...settled, parts: [] }
    ]

    for (const candidate of candidates) {
      const merged = graftRefreshedTailOntoBackfill(fresh, [...previous, candidate])
      expect(merged).toEqual([previous[0], ...fresh, candidate])
      expect(merged.at(-1)).toBe(candidate)
      // A settled tool after unbound content cannot borrow an earlier turn's anchor.
      expect(graftRefreshedTailOntoBackfill(fresh, [...previous, candidate, settled])).toEqual([
        previous[0],
        ...fresh,
        candidate,
        settled
      ])
    }

    // A card whose parts settled while its holder is still `pending` (the
    // turn keeps streaming after the answer) is history, not a live tail:
    // it anchors after its durable predecessor instead of drifting below
    // newer rows, and keeps its slot when the pending bit later flips.
    const pendingHolder = { ...settled, pending: true }
    const sibling = question('setup_mcp', { response: 'On' })

    expect(graftRefreshedTailOntoBackfill(fresh, [...previous, pendingHolder])).toEqual([
      previous[0],
      fresh[0],
      fresh[1],
      pendingHolder,
      fresh[2],
      fresh[3]
    ])
    expect(graftRefreshedTailOntoBackfill(fresh, [...previous, pendingHolder, sibling])).toEqual([
      previous[0],
      fresh[0],
      fresh[1],
      pendingHolder,
      sibling,
      fresh[2],
      fresh[3]
    ])

    // A shared page-local tool fold remains an ordering barrier even when
    // fresh-page precedence suppresses its old copy in the window.
    const localRows = toChatMessages([
      { id: 10, role: 'user', content: 'Earlier prompt', timestamp: 1 },
      { id: 30, role: 'user', content: 'Read a file', timestamp: 1 },
      { id: 32, role: 'tool', content: 'File read complete', timestamp: 1 }
    ] as SessionMessage[])

    const pageRows = toChatMessages([
      { id: 20, role: 'assistant', content: 'Earlier reply', timestamp: 1 },
      { id: 30, role: 'user', content: 'Read a file', timestamp: 1 },
      { id: 32, role: 'tool', content: 'File read complete', timestamp: 1 },
      { id: 40, role: 'user', content: 'Next prompt', timestamp: 1 },
      { id: 50, role: 'assistant', content: 'Next reply', timestamp: 1 }
    ] as SessionMessage[])

    expect(localRows.at(-1)?.rowId).toBeUndefined()
    expect(localRows.at(-1)?.durableComplete).toBe(false)
    expect(graftRefreshedTailOntoBackfill(pageRows, [...localRows, settled])).toEqual([
      localRows[0],
      ...pageRows,
      settled
    ])

    const unanchored = [settled, ...previous]
    expect(graftRefreshedTailOntoBackfill(fresh, unanchored)).toEqual([settled, previous[0], ...fresh])
    expect(graftRefreshedTailOntoBackfill(fresh, [])).toBe(fresh)
    expect(graftRefreshedTailOntoBackfill(fresh, fresh)).toBe(fresh)
    expect(graftRefreshedTailOntoBackfill(fresh, [row(100, 'user'), settled])).toBe(fresh)
    const authoritative = { ...settled, pending: true }
    expect(graftRefreshedTailOntoBackfill([...fresh, authoritative], [...previous, settled])).toEqual([
      previous[0],
      ...fresh,
      authoritative
    ])
  })
})

describe('graftRefreshedTailOntoBackfill settled-card continuity across exits', () => {
  const ids = (messages: ChatMessage[]): string[] => messages.map(message => message.id)

  /** Messages that would paint this call as an interactive card. */
  const carriersOf = (messages: ChatMessage[], toolCallId: string): ChatMessage[] =>
    messages.filter(message => message.parts.some(part => part.type === 'tool-call' && part.toolCallId === toolCallId))

  // Row order alone cannot see a duplicate card: the same toolCallId carried by
  // both the standalone card and the final reply row paints two cards, because
  // the renderer keys on messageId as well as toolCallId. Assert the part.
  const expectPaintedOnceOnCard = (messages: ChatMessage[], card: ChatMessage, toolCallId: string): void => {
    const carriers = carriersOf(messages, toolCallId)

    expect(carriers).toHaveLength(1)
    expect(carriers[0]).toBe(card)
  }

  /** The exact composition the periodic background refresh applies. */
  const refreshed = (page: ChatMessage[], previous: ChatMessage[]): ChatMessage[] =>
    preserveLocalSystemNotices(
      preserveLocalAssistantErrors(
        preserveLocalPendingTurnMessages(graftRefreshedTailOntoBackfill(page, previous), previous),
        previous
      ),
      previous
    )

  it('keeps settled cards after their predecessor on the prefix-replace refresh', () => {
    const clarify = question('clarify', { response: 'File A' })
    const setup = question('setup_mcp', { response: 'On' })
    const previous = [row(10, 'user'), row(20, 'assistant'), row(30, 'user'), clarify, setup]
    const page = [row(20, 'assistant'), row(30, 'user'), row(40, 'assistant'), row(50, 'user')]

    const merged = graftRefreshedTailOntoBackfill(page, previous)

    expect(ids(merged)).toEqual([
      previous[0].id,
      page[0].id,
      page[1].id,
      clarify.id,
      setup.id,
      page[2].id,
      page[3].id
    ])
    // The window's own card objects survive; no second copy is minted.
    expect(merged.filter(message => message.id === clarify.id)).toEqual([clarify])
    expect(merged.filter(message => message.id === setup.id)).toEqual([setup])
    expectPaintedOnceOnCard(merged, clarify, 'request-clarify')
    expectPaintedOnceOnCard(merged, setup, 'request-setup_mcp')
  })

  it('keeps settled cards when the page replaces the whole window (anchor at 0)', () => {
    const clarify = question('clarify', { response: 'File A' })
    const previous = [row(10, 'user'), row(20, 'assistant'), clarify]
    const page = [row(10, 'user'), row(20, 'assistant'), row(30, 'user')]

    const merged = graftRefreshedTailOntoBackfill(page, previous)

    expect(ids(merged)).toEqual([page[0].id, page[1].id, clarify.id, page[2].id])
    expectPaintedOnceOnCard(merged, clarify, 'request-clarify')
  })

  it('keeps settled cards after their predecessor deep in a multi-page window', () => {
    const clarify = question('clarify', { response: 'File A' })
    const setup = question('setup_mcp', { response: 'On' })
    const previous = Array.from({ length: 12 }, (_, index) => row((index + 1) * 10, index % 2 ? 'assistant' : 'user'))
    previous.push(clarify, setup)
    const page = Array.from({ length: 8 }, (_, index) => row((index + 7) * 10, index % 2 ? 'user' : 'assistant'))

    const merged = graftRefreshedTailOntoBackfill(page, previous)
    const clarifyIndex = merged.findIndex(message => message.id === clarify.id)

    expect(clarifyIndex).toBeGreaterThan(0)
    expect(merged[clarifyIndex - 1].rowId).toBe(120)
    expect(merged[clarifyIndex + 1].id).toBe(setup.id)
    expect(merged[clarifyIndex + 2].rowId).toBe(130)
  })

  it('stays anchored on the next ordinary refresh instead of being destroyed by it', () => {
    const clarify = question('clarify', { response: 'File A' })
    const previous = [row(10, 'user'), row(30, 'user'), clarify]
    const overlapPage = [row(20, 'assistant'), row(30, 'user'), row(40, 'assistant'), row(50, 'user')]
    const first = graftRefreshedTailOntoBackfill(overlapPage, previous)
    const nextPage = [row(20, 'assistant'), row(30, 'user'), row(40, 'assistant'), row(50, 'user'), row(60, 'assistant')]

    const second = graftRefreshedTailOntoBackfill(nextPage, first)

    expect(ids(second)).toEqual(ids(first).concat(nextPage[4].id))
    expectPaintedOnceOnCard(second, clarify, 'request-clarify')
    expectPaintedOnceOnCard(first, clarify, 'request-clarify')
    // Re-running the same refresh is a no-op in identity terms.
    expect(ids(graftRefreshedTailOntoBackfill(overlapPage, first))).toEqual(ids(first))
  })

  it('holds the card after its predecessor through the full background-refresh chain', () => {
    const pendingHolder = { ...question('clarify', { response: 'File A' }), pending: true }
    const previous = [row(10, 'user'), row(30, 'user'), pendingHolder]
    const page = [row(20, 'assistant'), row(30, 'user'), row(40, 'assistant'), row(50, 'user')]

    const merged = refreshed(page, previous)

    expect(ids(merged)).toEqual([previous[0].id, page[0].id, page[1].id, pendingHolder.id, page[2].id, page[3].id])
  })

  it('holds the card through the tile-delegate resume composition', () => {
    const pendingHolder = { ...question('clarify', { response: 'File A' }), pending: true }
    const previous = [row(10, 'user'), row(30, 'user'), pendingHolder]
    const page = [row(20, 'assistant'), row(30, 'user'), row(40, 'assistant'), row(50, 'user')]

    // mergeTileTranscript: graft, then reconcileResumeMessages + pending.
    const persisted = graftRefreshedTailOntoBackfill(page, previous)
    const merged = preserveLocalPendingTurnMessages(reconcileResumeMessages(persisted, previous), previous)

    expect(ids(merged)).toEqual([previous[0].id, page[0].id, page[1].id, pendingHolder.id, page[2].id, page[3].id])
  })

  it('retires a settled card whose neighbours the page rewrote away', () => {
    const clarify = question('clarify', { response: 'File A' })
    const previous = [row(90, 'user'), row(100, 'assistant'), clarify]
    const page = [row(200, 'user'), row(210, 'assistant')]

    expect(graftRefreshedTailOntoBackfill(page, previous)).toBe(page)
  })

  it('does not resurrect a durable-addressed fold the page replaced', () => {
    const fold = {
      ...question('clarify', { response: 'File A' }),
      parts: [
        {
          type: 'tool-call' as const,
          toolCallId: 'request-clarify',
          toolName: 'clarify',
          result: { response: 'File A' },
          sourceRowId: 30
        }
      ]
    }
    const previous = [row(10, 'user'), row(30, 'user'), fold]
    const page = [row(10, 'user'), row(30, 'user'), row(40, 'assistant')]

    expect(ids(graftRefreshedTailOntoBackfill(page, previous))).toEqual(ids(page))
  })

  // The shapes below put the card between its user row and the turn's final
  // reply, with the page re-emitting that reply without the tool part — the
  // fold `retainCompletedTurnTools` was written for. Anchoring must not also
  // re-attach the part to the reply: one call, one painted card.
  it('paints an anchored call once, on the standalone card, at the anchor-0 exit', () => {
    const clarify = question('clarify', { response: 'File A' })
    const previous = [row(30, 'user'), clarify, row(40, 'assistant')]
    const page = [row(30, 'user'), row(40, 'assistant'), row(50, 'user')]

    const merged = graftRefreshedTailOntoBackfill(page, previous)

    expect(ids(merged)).toEqual([page[0].id, clarify.id, page[1].id, page[2].id])
    expectPaintedOnceOnCard(merged, clarify, 'request-clarify')
    const reply = merged.find(message => message.rowId === 40)

    expect(reply?.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'request-clarify')).toBe(false)
  })

  it('paints an anchored call once, on the standalone card, at the prefix-replace exit', () => {
    const clarify = question('clarify', { response: 'File A' })
    const previous = [row(10, 'assistant'), row(20, 'user'), clarify, row(30, 'assistant')]
    const page = [row(20, 'user'), row(30, 'assistant'), row(40, 'user')]

    const merged = graftRefreshedTailOntoBackfill(page, previous)

    expect(ids(merged)).toEqual([previous[0].id, page[0].id, clarify.id, page[1].id, page[2].id])
    expectPaintedOnceOnCard(merged, clarify, 'request-clarify')
    const reply = merged.find(message => message.rowId === 30)

    expect(reply?.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'request-clarify')).toBe(false)
  })

  it('paints an anchored call once across a repeated ordinary refresh', () => {
    const clarify = question('clarify', { response: 'File A' })
    const previous = [row(30, 'user'), clarify, row(40, 'assistant')]
    const firstPage = [row(20, 'assistant'), row(30, 'user'), row(40, 'assistant'), row(50, 'user')]
    const first = graftRefreshedTailOntoBackfill(firstPage, previous)

    expect(ids(first)).toEqual([firstPage[0].id, firstPage[1].id, clarify.id, firstPage[2].id, firstPage[3].id])
    expectPaintedOnceOnCard(first, clarify, 'request-clarify')

    const nextPage = [...firstPage, row(60, 'assistant')]
    const second = graftRefreshedTailOntoBackfill(nextPage, first)

    expect(ids(second)).toEqual([...ids(first), nextPage[4].id])
    expectPaintedOnceOnCard(second, clarify, 'request-clarify')
  })
})
