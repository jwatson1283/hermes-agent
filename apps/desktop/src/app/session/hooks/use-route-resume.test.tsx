import { cleanup, render } from '@testing-library/react'
import type { MutableRefObject } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { announceGoneSessionDraft } from '@/store/composer'
import type * as ComposerStore from '@/store/composer'
import { beginGatewaySwitch, endGatewaySwitch } from '@/store/gateway-switch'
import { $resumeExhaustedSessionId, setResumeExhaustedSessionId } from '@/store/session'
import type { SessionProfileRoute } from '@/store/session-request-router'
import { markSelectionRestore } from '@/store/session-states'
import type * as SessionStatesStore from '@/store/session-states'

import { useRouteResume } from './use-route-resume'

// The hook only arms the boot-restore one-shot; the listener consuming it lives
// in the real store (covered by session-states.test.ts). Mock that one export so
// the harness can assert on it, but keep the module's atoms: gateway-switch's
// transitive imports (use-background-sync -> todos) compute off them.
vi.mock('@/store/session-states', async importOriginal => ({
  ...(await importOriginal<typeof SessionStatesStore>()),
  markSelectionRestore: vi.fn()
}))

// Keep the stashed-draft handoff observable: the #151652 convergence must
// announce the dead session's draft exactly like the verifiable-gone path does.
vi.mock('@/store/composer', async importOriginal => ({
  ...(await importOriginal<typeof ComposerStore>()),
  announceGoneSessionDraft: vi.fn()
}))

interface HarnessProps {
  activeSessionId: null | string
  activeSessionIdRef: MutableRefObject<null | string>
  creatingSessionRef: MutableRefObject<boolean>
  currentView: string
  freshDraftReady: boolean
  gatewayState: string
  locationPathname: string
  resumeSession: (
    sessionId: string,
    focus: boolean,
    ownerRoute?: SessionProfileRoute,
    options?: { authoritativeSnapshot?: boolean }
  ) => Promise<unknown>
  resumeFailedSessionId?: null | string
  resumeExhaustedSessionId?: null | string
  sessionResumeRequest?: null | {
    authoritativeSnapshot?: boolean
    ownerRoute?: SessionProfileRoute
    sequence: number
    sessionId: string
  }
  routedSessionId: null | string
  runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>>
  selectedStoredSessionId: null | string
  selectedStoredSessionIdRef: MutableRefObject<null | string>
  startFreshSessionDraft: (
    options: boolean | { preserveRoute?: boolean; replaceRoute?: boolean; rotateFreshDraftKey?: boolean }
  ) => unknown
}

function RouteResumeHarness({
  resumeFailedSessionId = null,
  resumeExhaustedSessionId = null,
  sessionResumeRequest = null,
  ...props
}: HarnessProps) {
  useRouteResume({ ...props, resumeExhaustedSessionId, resumeFailedSessionId, sessionResumeRequest })

  return null
}

describe('useRouteResume', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
    vi.restoreAllMocks()
  })

  it('does not resume stale routed session A while the create guard holds selection on B (#66057)', () => {
    // createBackendSessionForSend updates refs/atoms to B and navigates, but the
    // router can still report A for a tick. While creatingSessionRef is true,
    // stuckOnRoutedSession must NOT treat that as "stranded on A" and call
    // resumeSession(A) (jump-back bug).
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-B' }
    const creatingSessionRef = { current: true }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-B', 'runtime-B']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-B' }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-A"
        activeSessionIdRef={{ current: 'runtime-A' }}
        creatingSessionRef={{ current: false }}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-A"
        resumeSession={resumeSession}
        routedSessionId="session-A"
        runtimeIdByStoredSessionIdRef={{ current: new Map([['session-A', 'runtime-A']]) }}
        selectedStoredSessionId="session-A"
        selectedStoredSessionIdRef={{ current: 'session-A' }}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    // Simulate post-create: refs/atoms already on B, route still on A, create
    // guard still held until the router catches up.
    rerender(
      <RouteResumeHarness
        activeSessionId="runtime-B"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-A"
        resumeSession={resumeSession}
        routedSessionId="session-A"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-B"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('holds the create guard until the route catches up to the created session (#66057)', () => {
    // While creatingSessionRef is true, even the stale-route + moved-selection
    // shape must not resume. (Belt + guard: selectionMovedAheadOfRoute alone
    // also blocks; this asserts the creatingSessionRef gate still works.)
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const creatingSessionRef = { current: true }
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-B' }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-B' }

    render(
      <RouteResumeHarness
        activeSessionId="runtime-B"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-A"
        resumeSession={resumeSession}
        routedSessionId="session-A"
        runtimeIdByStoredSessionIdRef={{ current: new Map([['session-B', 'runtime-B']]) }}
        selectedStoredSessionId="session-B"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('recovers by resuming A after create timeout when the route never catches up to B', () => {
    // Post-timeout shape: creatingSessionRef false, selection/active on B, route
    // still on A. selectionMovedAheadOfRoute must NOT keep blocking once the
    // pending-create hold is gone — stuckOnRoutedSession should resume A so
    // ChatView leaves its route/selection mismatch loading state.
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-A' }
    const creatingSessionRef = { current: false }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-A' }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-A"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-A"
        resumeSession={resumeSession}
        routedSessionId="session-A"
        runtimeIdByStoredSessionIdRef={{ current: new Map([['session-A', 'runtime-A']]) }}
        selectedStoredSessionId="session-A"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    // Create moved selection/runtime to B; safety timeout already released the
    // guard; router never left A.
    activeSessionIdRef.current = 'runtime-B'
    selectedStoredSessionIdRef.current = 'session-B'
    creatingSessionRef.current = false
    rerender(
      <RouteResumeHarness
        activeSessionId="runtime-B"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-A"
        resumeSession={resumeSession}
        routedSessionId="session-A"
        runtimeIdByStoredSessionIdRef={{ current: new Map([['session-B', 'runtime-B']]) }}
        selectedStoredSessionId="session-B"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-A', true)
  })

  it('does not re-resume the old session during a /:sid -> /new transition', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-1' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-1', 'runtime-1']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-1' }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-1"
        resumeSession={resumeSession}
        routedSessionId="session-1"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-1"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    // Simulate startFreshSessionDraft state updates landing before route update.
    activeSessionIdRef.current = null
    selectedStoredSessionIdRef.current = null
    rerender(
      <RouteResumeHarness
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/new"
        resumeSession={resumeSession}
        routedSessionId={null}
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('honors an explicit resume request on /:sid even while a fresh draft is staged', () => {
    // A gateway/profile switch stages a fresh draft (wipeSessionListsForGatewaySwitch)
    // but deliberately leaves the URL on /:sid. In that state pathnameChanged,
    // gatewayBecameOpen and stuckOnRoutedSession are all false, so an explicit
    // request (plugin/SDK reselect, 4001 recovery) is the ONLY lever left — it
    // must still fire. Filtering doomed ids happens at requestSessionResume and
    // resumeSession, not by guessing from freshDraftReady.
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: null }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map<string, string>() }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }

    const props = {
      activeSessionId: null,
      activeSessionIdRef,
      creatingSessionRef,
      currentView: 'chat',
      freshDraftReady: true,
      gatewayState: 'open',
      locationPathname: '/session-1',
      resumeSession,
      routedSessionId: 'session-1',
      runtimeIdByStoredSessionIdRef,
      selectedStoredSessionId: null,
      selectedStoredSessionIdRef,
      startFreshSessionDraft
    }

    const { rerender } = render(<RouteResumeHarness {...props} />)

    resumeSession.mockClear()

    rerender(<RouteResumeHarness {...props} sessionResumeRequest={{ sequence: 1, sessionId: 'session-1' }} />)

    expect(resumeSession).toHaveBeenCalledWith('session-1', true)
  })

  it('self-heals a stranded routed session (null selected/active, same pathname, not a fresh draft)', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-1' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-1', 'runtime-1']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-1' }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-1"
        resumeSession={resumeSession}
        routedSessionId="session-1"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-1"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    // A create/stream race nulls selected/active but the route stays on the
    // session and freshDraftReady is false (NOT a new-chat transition).
    activeSessionIdRef.current = null
    selectedStoredSessionIdRef.current = null
    rerender(
      <RouteResumeHarness
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-1"
        resumeSession={resumeSession}
        routedSessionId="session-1"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-1', true)
  })

  it('resumes when pathname changes to a routed session', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: null }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map() }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady
        gatewayState="open"
        locationPathname="/"
        resumeSession={resumeSession}
        routedSessionId={null}
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    rerender(
      <RouteResumeHarness
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady
        gatewayState="open"
        locationPathname="/session-2"
        resumeSession={resumeSession}
        routedSessionId="session-2"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-2', true)
  })

  it('arms the boot-restore one-shot for the FIRST resume only (⌘R tab persistence)', () => {
    // Factory mocks survive restoreAllMocks — drop calls earlier tests made.
    vi.mocked(markSelectionRestore).mockClear()
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: null }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map() }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }

    const props = {
      activeSessionId: null,
      activeSessionIdRef,
      creatingSessionRef,
      currentView: 'chat',
      freshDraftReady: false,
      gatewayState: 'open',
      resumeSession,
      runtimeIdByStoredSessionIdRef,
      selectedStoredSessionId: null,
      selectedStoredSessionIdRef,
      startFreshSessionDraft
    }

    // Cold start: the window mounts already routed at /session-1 (the reload).
    const { rerender } = render(
      <RouteResumeHarness {...props} locationPathname="/session-1" routedSessionId="session-1" />
    )

    expect(resumeSession).toHaveBeenCalledWith('session-1', true)
    expect(markSelectionRestore).toHaveBeenCalledTimes(1)

    // A later route change is a real navigation: resume fires, one-shot doesn't.
    rerender(<RouteResumeHarness {...props} locationPathname="/session-2" routedSessionId="session-2" />)

    expect(resumeSession).toHaveBeenCalledWith('session-2', true)
    expect(markSelectionRestore).toHaveBeenCalledTimes(1)
  })

  it('resumes the selected route again when the gateway reconnects', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-1' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-1', 'runtime-1']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-1' }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-1"
        resumeSession={resumeSession}
        routedSessionId="session-1"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-1"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    rerender(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="closed"
        locationPathname="/session-1"
        resumeSession={resumeSession}
        routedSessionId="session-1"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-1"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    rerender(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-1"
        resumeSession={resumeSession}
        routedSessionId="session-1"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-1"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-1', true)
  })

  it('re-resumes an already-active same route when a plugin explicitly requests hydration', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-1' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-1', 'runtime-1']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-1' }

    const props = {
      activeSessionId: 'runtime-1',
      activeSessionIdRef,
      creatingSessionRef,
      currentView: 'chat',
      freshDraftReady: false,
      gatewayState: 'open',
      locationPathname: '/session-1',
      resumeSession,
      routedSessionId: 'session-1',
      runtimeIdByStoredSessionIdRef,
      selectedStoredSessionId: 'session-1',
      selectedStoredSessionIdRef,
      startFreshSessionDraft
    }

    const { rerender } = render(<RouteResumeHarness {...props} />)
    expect(resumeSession).not.toHaveBeenCalled()

    rerender(<RouteResumeHarness {...props} sessionResumeRequest={{ sequence: 1, sessionId: 'session-1' }} />)

    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-1', true)
  })

  it('does not reuse a stale plugin owner route after pathname navigation', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-1' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-1', 'runtime-1']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-1' }

    const ownerRoute: SessionProfileRoute = {
      connectionId: 'source-a',
      mode: 'remote',
      profile: 'worker',
      targetProfile: 'backend-worker'
    }

    const request = { ownerRoute, sequence: 1, sessionId: 'session-1' }

    const props = {
      activeSessionId: 'runtime-1',
      activeSessionIdRef,
      creatingSessionRef,
      currentView: 'chat',
      freshDraftReady: false,
      gatewayState: 'open',
      resumeSession,
      runtimeIdByStoredSessionIdRef,
      selectedStoredSessionId: 'session-1',
      selectedStoredSessionIdRef,
      sessionResumeRequest: request,
      startFreshSessionDraft
    }

    const { rerender } = render(
      <RouteResumeHarness {...props} locationPathname="/session-1" routedSessionId="session-1" />
    )

    expect(resumeSession).toHaveBeenCalledWith('session-1', true, ownerRoute)
    resumeSession.mockClear()

    rerender(<RouteResumeHarness {...props} locationPathname="/session-2" routedSessionId="session-2" />)

    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-2', true)
  })

  it('preserves an active new-chat session when the gateway reconnects (#53374)', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-1' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map<string, string>() }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }

    // First render: gateway CLOSED on the new-chat route with an active runtime
    // session (the machine just woke; the WS dropped mid-chat).
    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="closed"
        locationPathname="/"
        resumeSession={resumeSession}
        routedSessionId={null}
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    // Sleep/wake: the gateway reopens, nothing navigated. The active chat must
    // survive — no forced fresh draft, no new session.
    rerender(
      <RouteResumeHarness
        activeSessionId="runtime-1"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/"
        resumeSession={resumeSession}
        routedSessionId={null}
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(startFreshSessionDraft).not.toHaveBeenCalled()
    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('does not re-resume the old session when the new profile gateway opens before /new commits (#68594)', () => {
    const resumeSession = vi.fn(async () => undefined)
    const startFreshSessionDraft = vi.fn()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-a' }
    const creatingSessionRef = { current: false }
    const runtimeIdByStoredSessionIdRef = { current: new Map([['session-a', 'runtime-a']]) }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-a' }

    const { rerender } = render(
      <RouteResumeHarness
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady={false}
        gatewayState="open"
        locationPathname="/session-a"
        resumeSession={resumeSession}
        routedSessionId="session-a"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    expect(resumeSession).not.toHaveBeenCalled()

    // Profile switch: clear refs, set freshDraftReady, close profile A gateway.
    activeSessionIdRef.current = null
    selectedStoredSessionIdRef.current = null
    rerender(
      <RouteResumeHarness
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady
        gatewayState="closed"
        locationPathname="/session-a"
        resumeSession={resumeSession}
        routedSessionId="session-a"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    // Profile B gateway opens before React Router commits /new.
    rerender(
      <RouteResumeHarness
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        creatingSessionRef={creatingSessionRef}
        currentView="chat"
        freshDraftReady
        gatewayState="open"
        locationPathname="/session-a"
        resumeSession={resumeSession}
        routedSessionId="session-a"
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        startFreshSessionDraft={startFreshSessionDraft}
      />
    )

    // Must NOT resume session-a: the fresh draft transition is active.
    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('re-attaches the routed session after a connection-switch wipe, repeatedly (#151652)', () => {
    // Post-fix wipe state: startFreshSessionDraft({preserveRoute:true}) at
    // /:sid no longer claims freshDraftReady (the route still names a live
    // session), so the gateway reopening must resume it instead of leaving
    // a permanent spinner over a suppressed thread. Driven twice: the
    // state must stay coherent after repeated switches, not just once.
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-a' }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-a' }
    const creatingSessionRef: MutableRefObject<boolean> = { current: false }
    const runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>> = {
      current: new Map([['session-a', 'runtime-a']])
    }
    // resumeSession sets the selection ref synchronously at entry (real
    // behavior); model it so later renders don't re-dispatch.
    const resumeSession = vi.fn(async (sessionId: string) => {
      selectedStoredSessionIdRef.current = sessionId
    })
    const startFreshSessionDraft = vi.fn()

    const base = {
      creatingSessionRef,
      currentView: 'chat',
      freshDraftReady: false,
      locationPathname: '/session-a',
      resumeSession,
      routedSessionId: 'session-a',
      runtimeIdByStoredSessionIdRef,
      startFreshSessionDraft
    }

    const { rerender } = render(
      <RouteResumeHarness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    expect(resumeSession).not.toHaveBeenCalled()

    for (let cycle = 0; cycle < 2; cycle += 1) {
      // Connection switch: wipe nulls selection/runtime, gateway closes...
      activeSessionIdRef.current = null
      selectedStoredSessionIdRef.current = null
      rerender(
        <RouteResumeHarness
          {...base}
          activeSessionId={null}
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="closed"
          selectedStoredSessionId={null}
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      expect(resumeSession).toHaveBeenCalledTimes(cycle)

      // ...and the new gateway opens: the routed transcript re-attaches.
      rerender(
        <RouteResumeHarness
          {...base}
          activeSessionId={null}
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="open"
          selectedStoredSessionId={null}
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      expect(resumeSession).toHaveBeenCalledTimes(cycle + 1)
      expect(resumeSession).toHaveBeenLastCalledWith('session-a', true)

      // Resume landed: selection + runtime bound, later renders stay quiet.
      activeSessionIdRef.current = 'runtime-a'
      rerender(
        <RouteResumeHarness
          {...base}
          activeSessionId="runtime-a"
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="open"
          selectedStoredSessionId="session-a"
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      expect(resumeSession).toHaveBeenCalledTimes(cycle + 1)
    }

    expect(startFreshSessionDraft).not.toHaveBeenCalled()
  })
})

describe('useRouteResume bounded auto-retry after a failed resume', () => {
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.clearAllMocks()
    vi.restoreAllMocks()
    setResumeExhaustedSessionId(null)
  })

  // Common stranded-window props: gateway open, route on the session, no runtime
  // yet, and the ref already synced to the route (resumeSession sets it at entry
  // before failing) — the exact state that defeats the main effect's self-heal.
  function strandedProps(resumeSession: (sid: string, focus: boolean) => Promise<unknown>) {
    return {
      activeSessionId: null,
      activeSessionIdRef: { current: null } as MutableRefObject<null | string>,
      creatingSessionRef: { current: false },
      currentView: 'chat',
      freshDraftReady: false,
      gatewayState: 'open',
      locationPathname: '/session-1',
      resumeSession,
      routedSessionId: 'session-1',
      runtimeIdByStoredSessionIdRef: { current: new Map<string, string>() },
      selectedStoredSessionId: 'session-1',
      // Synced to the route by the failed resume's synchronous entry-write.
      selectedStoredSessionIdRef: { current: 'session-1' } as MutableRefObject<null | string>,
      startFreshSessionDraft: vi.fn()
    }
  }

  it('retries the resume on backoff when the routed session is flagged as failed', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)

    render(<RouteResumeHarness {...strandedProps(resumeSession)} resumeFailedSessionId="session-1" />)

    // The main effect fires one resume on mount (pathname-changed). Clear it so
    // we assert purely the bounded-retry effect's scheduled retry below.
    resumeSession.mockClear()

    // No immediate fire — the retry is scheduled behind the backoff timer.
    expect(resumeSession).not.toHaveBeenCalled()

    // First backoff window (1s) elapses → one retry.
    vi.advanceTimersByTime(1_000)
    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-1', true)
  })

  it('does NOT retry a failed session that is not the routed one', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)

    // The failure flag points at a different session than the route.
    render(<RouteResumeHarness {...strandedProps(resumeSession)} resumeFailedSessionId="other-session" />)
    resumeSession.mockClear() // drop the mount resume

    vi.advanceTimersByTime(10_000)
    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('skips the scheduled retry if the session already recovered when the timer fires', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)
    const props = strandedProps(resumeSession)

    render(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />)
    resumeSession.mockClear() // drop the mount resume

    // A resume landed while we waited: runtime is now bound.
    props.activeSessionIdRef.current = 'runtime-1'

    vi.advanceTimersByTime(8_000)
    expect(resumeSession).not.toHaveBeenCalled()
  })

  it('stops retrying after MAX_RESUME_RETRIES consecutive failures', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)
    const props = strandedProps(resumeSession)

    // Model the real re-arm loop: resumeSession clears $resumeFailedSessionId at
    // entry (null) and a repeat failure re-sets it ('session-1'). That null->id
    // toggle is what re-runs the effect and advances the bounded counter. The
    // routed session never changes, so the counter is NOT reset between cycles.
    const { rerender } = render(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />)
    resumeSession.mockClear() // drop the mount resume; count only the retries

    for (let i = 0; i < 8; i += 1) {
      vi.advanceTimersByTime(8_000) // fire the scheduled retry (if any)
      rerender(<RouteResumeHarness {...props} resumeFailedSessionId={null} />) // cleared at entry
      rerender(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />) // re-armed on failure
    }

    // Capped at MAX_RESUME_RETRIES (4): a persistently dead backend can't
    // hot-loop the resume forever.
    expect(resumeSession.mock.calls.length).toBe(4)

    // Once auto-retry gives up, the exhausted latch is armed for the routed
    // session so the chat view can swap the perpetual loader for an explicit
    // error + manual Retry instead of spinning forever.
    expect($resumeExhaustedSessionId.get()).toBe('session-1')
  })

  it('moves the route to /new when a post-switch resume never lands (#151652)', () => {
    vi.useFakeTimers()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: null }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }
    const startFreshSessionDraft = vi.fn()
    // resumeSession sets the selection ref synchronously at entry (real
    // behavior); model it so the retry timer's liveness re-check passes.
    const resumeSession = vi.fn(async (sessionId: string) => {
      selectedStoredSessionIdRef.current = sessionId
    })

    const props = {
      activeSessionId: null,
      activeSessionIdRef,
      creatingSessionRef: { current: false } as MutableRefObject<boolean>,
      currentView: 'chat',
      freshDraftReady: false,
      locationPathname: '/session-1',
      resumeSession,
      routedSessionId: 'session-1',
      runtimeIdByStoredSessionIdRef: { current: new Map<string, string>() } as MutableRefObject<Map<string, string>>,
      selectedStoredSessionId: null,
      selectedStoredSessionIdRef,
      startFreshSessionDraft
    }

    // Connection-switch wipe already happened (selection/runtime nulled,
    // route unchanged); the old gateway is closed, the new one opens next.
    // Mount FIRST — the hook captures the switch generation at mount, and in
    // the real app ContribWiring is mounted long before a switch — then commit
    // a switch so the next resume dispatches under a newer generation.
    const { rerender } = render(<RouteResumeHarness {...props} gatewayState="closed" />)
    expect(resumeSession).not.toHaveBeenCalled()

    const token = beginGatewaySwitch()
    endGatewaySwitch(token)

    // New backend opens: the re-attach resume dispatches. Selection/runtime
    // are nulled, so this attempt is tagged switch-originated.
    rerender(<RouteResumeHarness {...props} gatewayState="open" />)
    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenLastCalledWith('session-1', true)
    resumeSession.mockClear()

    // The session does not exist on the new backend: every resume fails and
    // re-arms resumeFailedSessionId (cleared at entry, re-set on failure).
    rerender(
      <RouteResumeHarness
        {...props}
        gatewayState="open"
        resumeFailedSessionId="session-1"
        selectedStoredSessionId="session-1"
      />
    )
    for (let i = 0; i < 8 && startFreshSessionDraft.mock.calls.length === 0; i += 1) {
      vi.advanceTimersByTime(8_000)
      rerender(
        <RouteResumeHarness
          {...props}
          gatewayState="open"
          resumeFailedSessionId={null}
          selectedStoredSessionId="session-1"
        />
      )
      rerender(
        <RouteResumeHarness
          {...props}
          gatewayState="open"
          resumeFailedSessionId="session-1"
          selectedStoredSessionId="session-1"
        />
      )
    }

    // Bounded retry exhausted (4 attempts): the route converges to /new
    // instead of arming the exhausted latch for a session this connection
    // can never serve. The stashed draft is handed to the fresh composer with
    // the same announcement the verifiable-gone path makes (#111868).
    expect(resumeSession.mock.calls.length).toBe(4)
    expect(announceGoneSessionDraft).toHaveBeenCalledWith('session-1')
    expect(startFreshSessionDraft).toHaveBeenCalledTimes(1)
    expect(startFreshSessionDraft).toHaveBeenCalledWith({ preserveRoute: false, replaceRoute: true })
    expect($resumeExhaustedSessionId.get()).toBeNull()
  })

  it('retires the switch tag once the re-attach lands, so a later failure keeps the Retry UI (#151652)', () => {
    // A tag left armed after a SUCCESSFUL post-switch re-attach would treat any
    // later terminal failure on that same session (backend restart, wedged
    // session) as "this backend cannot serve the id" and silently replace the
    // chat with /new ~15s later — no error, no Retry. Retirement hangs on the
    // runtime BINDING (a prop change), so `activeSessionId` must be an effect
    // dependency; a ref-only mutation re-runs nothing.
    vi.useFakeTimers()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: null }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }
    const startFreshSessionDraft = vi.fn()
    const resumeSession = vi.fn(async (sessionId: string) => {
      selectedStoredSessionIdRef.current = sessionId
    })

    const props = {
      activeSessionId: null as null | string,
      activeSessionIdRef,
      creatingSessionRef: { current: false } as MutableRefObject<boolean>,
      currentView: 'chat',
      freshDraftReady: false,
      locationPathname: '/session-1',
      resumeSession,
      routedSessionId: 'session-1',
      runtimeIdByStoredSessionIdRef: { current: new Map<string, string>() } as MutableRefObject<Map<string, string>>,
      selectedStoredSessionId: null as null | string,
      selectedStoredSessionIdRef,
      startFreshSessionDraft
    }

    const { rerender } = render(<RouteResumeHarness {...props} gatewayState="closed" />)

    const token = beginGatewaySwitch()
    endGatewaySwitch(token)

    // The re-attach dispatches under the new generation and is tagged.
    rerender(<RouteResumeHarness {...props} gatewayState="open" />)
    expect(resumeSession).toHaveBeenCalledTimes(1)

    // It LANDS: the runtime binds (prop + ref), selection is on the route.
    activeSessionIdRef.current = 'runtime-1'
    rerender(
      <RouteResumeHarness
        {...props}
        activeSessionId="runtime-1"
        gatewayState="open"
        selectedStoredSessionId="session-1"
      />
    )
    resumeSession.mockClear()

    // Much later: an unrelated reconnect resume on the SAME route fails
    // terminally and the runtime is gone again.
    activeSessionIdRef.current = null
    rerender(
      <RouteResumeHarness
        {...props}
        activeSessionId={null}
        gatewayState="open"
        resumeFailedSessionId="session-1"
        selectedStoredSessionId="session-1"
      />
    )

    for (let i = 0; i < 8 && startFreshSessionDraft.mock.calls.length === 0; i += 1) {
      vi.advanceTimersByTime(8_000)
      rerender(
        <RouteResumeHarness
          {...props}
          activeSessionId={null}
          gatewayState="open"
          resumeFailedSessionId={null}
          selectedStoredSessionId="session-1"
        />
      )
      rerender(
        <RouteResumeHarness
          {...props}
          activeSessionId={null}
          gatewayState="open"
          resumeFailedSessionId="session-1"
          selectedStoredSessionId="session-1"
        />
      )
    }

    // Pre-fix this navigated to a blank /new and never surfaced the error.
    expect(startFreshSessionDraft).not.toHaveBeenCalled()
    expect(announceGoneSessionDraft).not.toHaveBeenCalled()
    expect($resumeExhaustedSessionId.get()).toBe('session-1')
  })

  it('does not tag a cold boot at a /:sid deep link, so an exhausted restore keeps the Retry UI (#151652)', () => {
    // $gatewayState starts 'idle' and ContribWiring mounts unconditionally, so
    // the socket opening is ALWAYS an idle -> open transition with selection and
    // runtime null at a deep link — the same shape as a post-switch re-attach,
    // with no switch behind it. Inference tagged that too and turned a failed
    // cold-start restore into a silent /new.
    vi.useFakeTimers()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: null }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: null }
    const startFreshSessionDraft = vi.fn()
    const resumeSession = vi.fn(async (sessionId: string) => {
      selectedStoredSessionIdRef.current = sessionId
    })

    const props = {
      activeSessionId: null as null | string,
      activeSessionIdRef,
      creatingSessionRef: { current: false } as MutableRefObject<boolean>,
      currentView: 'chat',
      freshDraftReady: false,
      locationPathname: '/session-1',
      resumeSession,
      routedSessionId: 'session-1',
      runtimeIdByStoredSessionIdRef: { current: new Map<string, string>() } as MutableRefObject<Map<string, string>>,
      selectedStoredSessionId: null as null | string,
      selectedStoredSessionIdRef,
      startFreshSessionDraft
    }

    // Cold boot: no switch ran, so the generation never advances.
    const { rerender } = render(<RouteResumeHarness {...props} gatewayState="idle" />)
    rerender(<RouteResumeHarness {...props} gatewayState="open" />)
    expect(resumeSession).toHaveBeenCalledTimes(1)

    // The restore fails terminally (backend wedged, journal unreadable) and
    // stays failed through the bounded backoff.
    rerender(
      <RouteResumeHarness
        {...props}
        activeSessionId={null}
        gatewayState="open"
        resumeFailedSessionId="session-1"
        selectedStoredSessionId="session-1"
      />
    )

    for (let i = 0; i < 8 && startFreshSessionDraft.mock.calls.length === 0; i += 1) {
      vi.advanceTimersByTime(8_000)
      rerender(
        <RouteResumeHarness
          {...props}
          activeSessionId={null}
          gatewayState="open"
          resumeFailedSessionId={null}
          selectedStoredSessionId="session-1"
        />
      )
      rerender(
        <RouteResumeHarness
          {...props}
          activeSessionId={null}
          gatewayState="open"
          resumeFailedSessionId="session-1"
          selectedStoredSessionId="session-1"
        />
      )
    }

    // The user's chat still exists server-side; only this attempt failed. Show
    // the error + Retry over the preserved route instead of wiping it.
    expect(startFreshSessionDraft).not.toHaveBeenCalled()
    expect(announceGoneSessionDraft).not.toHaveBeenCalled()
    expect($resumeExhaustedSessionId.get()).toBe('session-1')
  })

  it('does not arm the exhausted latch while retries remain', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)
    const props = strandedProps(resumeSession)

    const { rerender } = render(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />)
    resumeSession.mockClear()

    // Two failure cycles — still under the 4-retry cap, so the latch must stay
    // clear and the loader keeps spinning (auto-recovery hasn't given up yet).
    for (let i = 0; i < 2; i += 1) {
      vi.advanceTimersByTime(8_000)
      rerender(<RouteResumeHarness {...props} resumeFailedSessionId={null} />)
      rerender(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />)
    }

    expect($resumeExhaustedSessionId.get()).toBeNull()
  })

  it('clears a stale exhausted latch when the route moves off the stranded session', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)
    const props = strandedProps(resumeSession)

    // Pre-arm the latch as if this session had exhausted its retries.
    setResumeExhaustedSessionId('session-1')

    // Route is now on a different, healthy session that is not flagged as
    // failed — the retry effect's "route moved off" branch clears the latch.
    render(
      <RouteResumeHarness
        {...props}
        activeSessionId="runtime-2"
        activeSessionIdRef={{ current: 'runtime-2' }}
        locationPathname="/session-2"
        resumeFailedSessionId={null}
        routedSessionId="session-2"
        selectedStoredSessionId="session-2"
        selectedStoredSessionIdRef={{ current: 'session-2' }}
      />
    )

    expect($resumeExhaustedSessionId.get()).toBeNull()
  })

  it('resets the retry counter for a fresh backoff cycle when the exhausted latch clears (manual retry, same session)', () => {
    vi.useFakeTimers()
    const resumeSession = vi.fn(async () => undefined)
    const props = strandedProps(resumeSession)

    // Phase A — exhaust the bounded auto-retry (counter → MAX) like a dead
    // backend. The resumeExhaustedSessionId prop stays null here: the hook sets
    // the store, which doesn't feed back into the prop in this harness.
    const { rerender } = render(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />)
    resumeSession.mockClear()

    for (let i = 0; i < 8; i += 1) {
      vi.advanceTimersByTime(8_000)
      rerender(<RouteResumeHarness {...props} resumeFailedSessionId={null} />)
      rerender(<RouteResumeHarness {...props} resumeFailedSessionId="session-1" />)
    }

    expect(resumeSession.mock.calls.length).toBe(4) // capped
    expect($resumeExhaustedSessionId.get()).toBe('session-1')

    // Phase B — user clicks Retry on the SAME stranded session. resumeSession
    // clears both latches at entry; the exhausted latch's armed->cleared edge
    // must reset the attempt counter so a fresh bounded cycle runs, not a single
    // one-shot attempt that immediately re-arms the error. Model the prop
    // transitions: reflect the armed latch, then clear it (retry), then re-arm
    // the failure latch on the fresh failure.
    resumeSession.mockClear()
    rerender(<RouteResumeHarness {...props} resumeExhaustedSessionId="session-1" resumeFailedSessionId="session-1" />)
    rerender(<RouteResumeHarness {...props} resumeExhaustedSessionId={null} resumeFailedSessionId={null} />)
    rerender(<RouteResumeHarness {...props} resumeExhaustedSessionId={null} resumeFailedSessionId="session-1" />)

    // A real retry fires again instead of staying pinned at MAX (which would
    // dispatch nothing). Without the reset the counter stays >= MAX and this
    // advance dispatches zero resumes.
    vi.advanceTimersByTime(8_000)
    expect(resumeSession.mock.calls.length).toBeGreaterThan(0)
  })

  it('does not burn retry attempts on unrelated re-renders during the backoff window', () => {
    vi.useFakeTimers()
    const props = strandedProps(vi.fn())

    // Mount schedules the first backoff timer. Then re-render repeatedly with a
    // fresh resumeSession identity (referential instability — a real dep change
    // for the retry effect) WITHOUT ever letting the timer fire. The old code
    // incremented the attempt counter at schedule time, so >= MAX re-renders
    // armed the exhausted error with zero resumes actually dispatched. The fix
    // only advances the counter when a timer truly fires, so the latch stays
    // clear no matter how many spurious re-renders happen mid-backoff.
    const { rerender } = render(
      <RouteResumeHarness {...props} resumeFailedSessionId="session-1" resumeSession={vi.fn(async () => undefined)} />
    )

    for (let j = 0; j < 8; j += 1) {
      rerender(
        <RouteResumeHarness {...props} resumeFailedSessionId="session-1" resumeSession={vi.fn(async () => undefined)} />
      )
    }

    expect($resumeExhaustedSessionId.get()).toBeNull()
  })
})
