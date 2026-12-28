import { beforeEach, describe, expect, it, vi } from 'vitest'

import { CanonicalDesktopProtocol } from '@/api/canonical-protocol'

// The desktop send path builds `session.create` params from the sticky new-chat
// intent or the live gateway, and canonical-protocol.prepare is the last hop
// that could drop the profile. Pin both so the payload contract is testable
// without a gateway socket.
const mocks = vi.hoisted(() => {
  const ensureGatewayProfile = vi.fn(async (_profile: string) => {})
  const ensureGatewayAgent = vi.fn(async (_connectionId: string, _profile: string) => {})
  const resolveNewChatOwnerRoute = vi.fn(() => null as null)

  return {
    ensureGatewayProfile,
    ensureGatewayAgent,
    resolveNewChatOwnerRoute,
    activeProfile: { current: 'default' },
    newChatProfile: { current: null as string | null }
  }
})

vi.mock('@/store/profile', () => ({
  $activeGatewayProfile: { get: () => mocks.activeProfile.current, set: vi.fn() },
  $newChatProfile: { get: () => mocks.newChatProfile.current, set: vi.fn() },
  ensureGatewayProfile: mocks.ensureGatewayProfile,
  ensureGatewayAgent: mocks.ensureGatewayAgent,
  normalizeProfileKey: (value: string | null | undefined) => (value ?? '').trim() || 'default',
  resolveNewChatOwnerRoute: mocks.resolveNewChatOwnerRoute,
  ambientNewChatProfile: () => mocks.activeProfile.current || 'default'
}))

vi.mock('@/store/session', () => ({
  $currentCwdExplicit: { get: () => true, set: vi.fn() },
  $currentFastMode: { get: () => false, set: vi.fn() },
  $currentReasoningEffort: { get: () => '', set: vi.fn() },
  $currentServiceTier: { get: () => '', set: vi.fn() },
  composerScopeForOwner: () => '',
  createFolderParams: (cwd: string) => ({ cwd, cwd_explicit: true }),
  getComposerModelSelection: () => ({ source: 'default', model: '', provider: '' }),
  getNewChatModelSelection: () => ({ source: 'default', model: '', provider: '' }),
  getComposerSelectionScope: () => ''
}))

vi.mock('@/store/gateway', () => ({
  requestGateway: vi.fn(),
  requestGatewayForAgent: vi.fn()
}))

import { desktopSessionCreateParams } from './session-create-request'

beforeEach(() => {
  mocks.activeProfile.current = 'default'
  mocks.newChatProfile.current = null
  mocks.ensureGatewayProfile.mockClear()
  mocks.ensureGatewayAgent.mockClear()
})

// #152382: the profile must ride `session.create` whenever one is selected. A
// socket launched as a named profile reads an omitted profile as its own launch
// profile, so dropping `default` (or any profile) silently rehomes the chat.
describe('session.create profile payload', () => {
  it('rides the active gateway profile onto the wire', async () => {
    mocks.activeProfile.current = 'football'

    const params = await desktopSessionCreateParams('/repo')
    expect(params.profile).toBe('football')
    expect(mocks.ensureGatewayProfile).toHaveBeenCalledWith('football')

    const wire = new CanonicalDesktopProtocol().prepare('session.create', params)
    expect(wire).toMatchObject({ profile: 'football', source: 'gui', cwd: '/repo' })
  })

  it('activates and rides a newly picked profile when the gateway is elsewhere', async () => {
    mocks.activeProfile.current = 'default'
    mocks.newChatProfile.current = 'work'

    const params = await desktopSessionCreateParams('/repo')
    expect(params.profile).toBe('work')
    expect(mocks.ensureGatewayProfile).toHaveBeenCalledWith('work')

    const wire = new CanonicalDesktopProtocol().prepare('session.create', params)
    expect(wire).toMatchObject({ profile: 'work', source: 'gui', cwd: '/repo' })
  })

  it('keeps the default profile on the wire when nothing is selected', async () => {
    mocks.activeProfile.current = 'default'
    mocks.newChatProfile.current = null

    const params = await desktopSessionCreateParams('/repo')
    expect(params.profile).toBe('default')

    // RT-26: `default` rides too, because a named launch profile owns the socket.
    const wire = new CanonicalDesktopProtocol().prepare('session.create', params)
    expect(wire).toMatchObject({ profile: 'default', source: 'gui', cwd: '/repo' })
  })

  it('falls back to default when the gateway profile is unset and nothing is picked', async () => {
    mocks.activeProfile.current = null as unknown as string
    mocks.newChatProfile.current = null

    const params = await desktopSessionCreateParams('/repo')
    expect(params.profile).toBe('default')

    const wire = new CanonicalDesktopProtocol().prepare('session.create', params)
    expect(wire).toMatchObject({ profile: 'default', source: 'gui', cwd: '/repo' })
  })

  it('does not change unrelated create fields', async () => {
    mocks.activeProfile.current = 'football'

    const params = await desktopSessionCreateParams('/repo')
    const wire = new CanonicalDesktopProtocol().prepare('session.create', params)

    expect(wire).toEqual({
      cwd: '/repo',
      cwd_explicit: true,
      profile: 'football',
      service_tier: 'normal',
      request_id: expect.any(String),
      source: 'gui'
    })
  })
})