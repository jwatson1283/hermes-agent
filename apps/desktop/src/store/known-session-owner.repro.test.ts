/**
 * F2 (#151990): a session id can match several rows when two connections
 * expose the same profile. The roster union must not return the first match —
 * that silently routes to the wrong gateway. It resolves only when the rows
 * agree, or when an open/routed hint names one of them, and fails closed
 * otherwise. The remembered scope (F1) is the separate fix for the ordinary
 * "one row per connection, opened under a route" case.
 */
import { beforeEach, describe, expect, it } from 'vitest'

import type { SessionInfo } from '@/types/hermes'

import { forgetSessionOwnerHintsForConnection, getSessionOwnerHint, knownSessionOwner, setSessionOwnerHint } from './session'

const row = (id: string, connectionId: string | undefined, profile: string): SessionInfo =>
  ({ id, connection_id: connectionId, profile }) as unknown as SessionInfo

const routeB = { connectionId: 'conn-b', profile: 'default' }
const routeC = { connectionId: 'conn-c', profile: 'default' }
const routeD = { connectionId: 'conn-d', profile: 'default' }

beforeEach(() => {
  forgetSessionOwnerHintsForConnection('conn-b')
  forgetSessionOwnerHintsForConnection('conn-c')
  forgetSessionOwnerHintsForConnection('conn-d')
})

describe('knownSessionOwner fails closed on ambiguous rows', () => {
  it('resolves a single tagged row', () => {
    expect(knownSessionOwner([row('cid-b-1', 'conn-b', 'default')], 'cid-b-1')).toEqual(routeB)
  })

  it('resolves duplicate rows that agree on one owner', () => {
    const rows = [row('cid-b-1', 'conn-b', 'default'), row('cid-b-1', 'conn-b', 'default')]

    expect(knownSessionOwner(rows, 'cid-b-1')).toEqual(routeB)
  })

  it('fails closed with several untagged rows', () => {
    const rows = [row('cid-c-1', undefined, 'default'), row('cid-c-1', undefined, 'default')]

    expect(knownSessionOwner(rows, 'cid-c-1')).toBeUndefined()
  })

  it('fails closed with several distinct owners and no hint', () => {
    const rows = [row('cid-c-1', 'conn-c', 'default'), row('cid-c-1', 'conn-b', 'default')]

    expect(knownSessionOwner(rows, 'cid-c-1')).toBeUndefined()
  })

  it('prefers a single hint over one row on a different connection', () => {
    setSessionOwnerHint('cid-c-1', routeB)

    expect(knownSessionOwner([row('cid-c-1', 'conn-c', 'default')], 'cid-c-1')).toEqual(routeB)
  })

  it('prefers a hint that names one of several owners', () => {
    setSessionOwnerHint('cid-c-1', routeB)

    const rows = [row('cid-c-1', 'conn-c', 'default'), row('cid-c-1', 'conn-b', 'default')]

    expect(knownSessionOwner(rows, 'cid-c-1')).toEqual(routeB)
  })

  it('does not prefer a hint that names no visible row when the tag set is ambiguous', () => {
    setSessionOwnerHint('cid-c-1', routeB)

    const rows = [row('cid-c-1', 'conn-c', 'default'), row('cid-c-1', 'conn-d', 'default')]

    expect(getSessionOwnerHint('cid-c-1')).toEqual(routeB)
    expect(knownSessionOwner(rows, 'cid-c-1')).toBeUndefined()
  })

  it('fails closed with two distinct hints', () => {
    setSessionOwnerHint('sid-2', routeB)
    setSessionOwnerHint('sid-2', routeC)

    const rows = [row('sid-2', 'conn-b', 'default'), row('sid-2', 'conn-c', 'default')]

    expect(getSessionOwnerHint('sid-2')).toBeUndefined()
    expect(knownSessionOwner(rows, 'sid-2')).toBeUndefined()
  })
})