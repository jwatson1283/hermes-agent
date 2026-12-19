// @vitest-environment jsdom
/**
 * F3 (#151990): the bot-scope index must not be rebuilt from map keys. A
 * live bot chat that has no scope map entry (unbound, or created before the
 * scope was recorded) must survive a prune of an unrelated legacy entry.
 *
 * Also pins F1: a bot chat opened under an explicit route resolves through the
 * remembered scope even when the roster union has a same-profile row on
 * another connection.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionInfo } from '@/types/hermes'

const SID_B = 'sid-b'
const SID_C = 'sid-c'

const scopeB = {
  workspaceMode: 'bots' as const,
  workspaceOwnerKey: 'bot:conn-b::default',
  ownerRoute: { connectionId: 'conn-b', profile: 'default' },
}

const scopeC = {
  workspaceMode: 'bots' as const,
  workspaceOwnerKey: 'bot:ops',
  ownerRoute: { connectionId: 'conn-c', profile: 'ops' },
}

const scopeCBlocked = {
  workspaceMode: 'bots' as const,
  workspaceOwnerKey: 'bot:blocked:ops',
  ownerRoute: { connectionId: 'conn-c', profile: 'ops' },
}

async function loadStates() {
  vi.resetModules()
  return await import('./session-states')
}

beforeEach(() => {
  localStorage.clear()
})

describe('bot scope persistence and prune', () => {
  it('remembers scopes and restores them across a module reload', async () => {
    const mod = await loadStates()
    mod.rememberBotChatScope(SID_B, scopeB)

    expect(mod.$botChatScopes.get()[SID_B]).toEqual(scopeB)
    expect(mod.$botChatSessionIds.get().has(SID_B)).toBe(true)

    vi.resetModules()
    const reloaded = await import('./session-states')

    expect(reloaded.$botChatScopes.get()[SID_B]).toEqual(scopeB)
  })

  it('prunes legacy bare scopes but keeps composite and blocked namespaces', async () => {
    const mod = await loadStates()
    mod.$botChatScopes.set({ [SID_B]: scopeB, [SID_C]: scopeC, [SID_C + '-blocked']: scopeCBlocked })
    mod.$botChatSessionIds.set(new Set([SID_B, SID_C, SID_C + '-blocked']))

    mod.pruneLegacyUnscopedBotScopes()

    expect(mod.$botChatScopes.get()[SID_B]).toBeDefined()
    expect(mod.$botChatScopes.get()[SID_C]).toBeUndefined()
    expect(mod.$botChatScopes.get()[SID_C + '-blocked']).toBeDefined()
    expect(mod.$botChatSessionIds.get().has(SID_B)).toBe(true)
    expect(mod.$botChatSessionIds.get().has(SID_C)).toBe(false)
    expect(mod.$botChatSessionIds.get().has(SID_C + '-blocked')).toBe(true)
  })

  it('keeps a live id that has no map entry when pruning a bare entry', async () => {
    const mod = await loadStates()
    mod.$botChatScopes.set({ [SID_C]: scopeC, [SID_B]: scopeB })
    mod.$botChatSessionIds.set(new Set([SID_B, SID_C, 'live-3']))

    mod.pruneLegacyUnscopedBotScopes()

    expect(mod.$botChatScopes.get()[SID_C]).toBeUndefined()
    expect(mod.$botChatSessionIds.get().has('live-3')).toBe(true)
    expect(mod.$botChatSessionIds.get().has(SID_B)).toBe(true)
  })

  it('does not rewrite the index from map keys on prune', async () => {
    // Map has an entry the index lacks; the index must not gain it.
    const mod = await loadStates()
    mod.$botChatScopes.set({ [SID_B]: scopeB, [SID_C]: scopeC })
    mod.$botChatSessionIds.set(new Set([SID_B, 'live-3']))

    mod.pruneLegacyUnscopedBotScopes()

    expect(mod.$botChatSessionIds.get().has(SID_C)).toBe(false)
    expect(mod.$botChatSessionIds.get().has('live-3')).toBe(true)
  })

  it('prefers the remembered route over a roster union with a same-profile sibling', async () => {
    const mod = await loadStates()
    const sessionMod = await import('./session')
    const hintMod = await import('./session')

    sessionMod.$sessions.set([
      { id: SID_B, connection_id: 'conn-c', profile: 'default' },
      { id: SID_B, connection_id: 'conn-b', profile: 'default' },
    ] as unknown as SessionInfo[])

    mod.$botChatScopes.set({
      [SID_B]: {
        workspaceMode: 'bots',
        workspaceOwnerKey: 'bot:conn-b::default',
        ownerRoute: { connectionId: 'conn-b', profile: 'default' },
      },
    })

    // The union is genuinely ambiguous (two distinct owners); the remembered
    // scope is what resolves it.
    expect(hintMod.knownSessionOwner(sessionMod.$sessions.get(), SID_B)).toBeUndefined()
    expect(mod.knownOwnerForSession(SID_B)).toEqual({ connectionId: 'conn-b', profile: 'default' })
  })
})