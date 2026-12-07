// Regression coverage for #151652 residuals (kanban t_fab09a8e): the chat
// surface across connection switches and transient disconnects.
//
// The parent fix (t_984dbb0b) pinned the two halves separately —
// startFreshSessionDraft no longer claims fresh-draft-ready at a live /:sid
// route, and useRouteResume re-attaches / converges instead of latching. This
// suite ties them to the actual ChatView render derivations
// (apps/desktop/src/app/chat/index.tsx): at every step of a switch /
// disconnect sequence it asserts what the user would see — loader vs splash
// vs the loaded thread — so a state that derives to a blank or splash over a
// live route, or that drops already-loaded messages, fails here even if each
// hook half is individually correct.
import { act, cleanup, render } from '@testing-library/react'
import type { MutableRefObject } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { shouldShowIntro } from '@/app/chat/intro-visibility'
import { isRouteSessionMismatch } from '@/app/chat/route-session-state'
import { lastVisibleMessageIsUser, routedSessionIsLoading, threadLoadingState } from '@/app/chat/thread-loading'
import type { ChatMessage } from '@/lib/chat-messages'
import { setResumeExhaustedSessionId } from '@/store/session'
import type { SessionProfileRoute } from '@/store/session-request-router'
import type * as SessionStatesStore from '@/store/session-states'

import { useRouteResume } from './use-route-resume'

// Partial: keep the store's atoms (gateway-switch's transitive imports compute
// off them); only the boot-restore one-shot needs stubbing in this harness.
vi.mock('@/store/session-states', async importOriginal => ({
  ...(await importOriginal<typeof SessionStatesStore>()),
  markSelectionRestore: vi.fn()
}))

interface ChatSnapshot {
  activeSessionId: null | string
  contextSwitching: boolean
  freshDraftReady: boolean
  // Mirrors ChatView's routedHasHistory (sessions list known to hold a
  // transcript for the routed id), computed upstream of the derivation.
  knownHistory: boolean
  messages: ChatMessage[]
  resumeExhaustedSessionId: null | string
  routedSessionId: null | string
  selectedSessionId: null | string
  sessions: { _lineage_root_id: null | string; id: string }[]
  transcriptStoredSessionId: null | string
}

/** The ChatView (primary window) derivation chain, in render order. */
function deriveChatView(snapshot: ChatSnapshot) {
  const messagesEmpty = snapshot.messages.length === 0
  const routeSessionMismatch = isRouteSessionMismatch(
    snapshot.routedSessionId,
    snapshot.selectedSessionId,
    snapshot.sessions,
    {
      activeRuntimeId: snapshot.activeSessionId,
      contextSwitching: snapshot.contextSwitching,
      messagesEmpty,
      transcriptStoredSessionId: snapshot.transcriptStoredSessionId
    }
  )
  const resumeExhausted =
    Boolean(snapshot.routedSessionId) && snapshot.resumeExhaustedSessionId === snapshot.routedSessionId
  const loadingSession = routedSessionIsLoading({
    activeSessionId: snapshot.activeSessionId,
    knownHistory: snapshot.knownHistory,
    messagesEmpty,
    resumeExhausted,
    routeSessionMismatch,
    routedSessionView: Boolean(snapshot.routedSessionId)
  })
  const threadLoading = threadLoadingState(loadingSession, false, false, lastVisibleMessageIsUser(snapshot.messages))
  const intro = shouldShowIntro({
    activeSessionId: snapshot.activeSessionId,
    auxiliaryWindow: false,
    enabled: true,
    freshDraftReady: snapshot.freshDraftReady,
    messagesEmpty,
    primary: true,
    routedSessionView: Boolean(snapshot.routedSessionId),
    selectedSessionId: snapshot.selectedSessionId
  })

  // ChatRuntimeBoundary: suppressMessages={routeSessionMismatch} swaps the
  // thread's messages for an empty list while the routed session loads.
  const visibleMessages = routeSessionMismatch ? [] : snapshot.messages

  return { intro, loadingSession, routeSessionMismatch, threadLoading, visibleMessages }
}

function message(id: string, role: ChatMessage['role']): ChatMessage {
  return { id, role, parts: [{ type: 'text', text: `${role}:${id}` }] }
}

const LOADED_MESSAGES = [message('u1', 'user'), message('a1', 'assistant')]
const SESSION_ROW = { id: 'session-a', _lineage_root_id: null }

function loadedSnapshot(overrides: Partial<ChatSnapshot> = {}): ChatSnapshot {
  return {
    activeSessionId: 'runtime-a',
    contextSwitching: false,
    freshDraftReady: false,
    knownHistory: true,
    messages: LOADED_MESSAGES,
    resumeExhaustedSessionId: null,
    routedSessionId: 'session-a',
    selectedSessionId: 'session-a',
    sessions: [SESSION_ROW],
    transcriptStoredSessionId: 'session-a',
    ...overrides
  }
}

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
  routedSessionId: null | string
  runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>>
  selectedStoredSessionId: null | string
  selectedStoredSessionIdRef: MutableRefObject<null | string>
  startFreshSessionDraft: (
    options: boolean | { preserveRoute?: boolean; replaceRoute?: boolean; rotateFreshDraftKey?: boolean }
  ) => unknown
}

function Harness({ resumeFailedSessionId = null, resumeExhaustedSessionId = null, ...props }: HarnessProps) {
  useRouteResume({ ...props, resumeExhaustedSessionId, resumeFailedSessionId, sessionResumeRequest: null })

  return null
}

describe('connection-switch chat rendering (#151652)', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.useRealTimers()
    setResumeExhaustedSessionId(null)
  })

  it('re-attaches an active chat after a connection switch instead of blanking it to a permanent loader', () => {
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-a' }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-a' }
    const creatingSessionRef: MutableRefObject<boolean> = { current: false }
    const runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>> = {
      current: new Map([['session-a', 'runtime-a']])
    }
    // Real resumeSession sets the selection ref synchronously at entry.
    const resumeSession = vi.fn(async (sessionId: string) => {
      selectedStoredSessionIdRef.current = sessionId
    })
    const startFreshSessionDraft = vi.fn()

    const base = {
      creatingSessionRef,
      currentView: 'chat',
      // Post-fix wipe decision at a live /:sid route (use-session-actions).
      freshDraftReady: false,
      locationPathname: '/session-a',
      resumeSession,
      routedSessionId: 'session-a',
      runtimeIdByStoredSessionIdRef,
      startFreshSessionDraft
    }

    // Steady state: the user is reading session-a, thread loaded.
    const { rerender } = render(
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    expect(resumeSession).not.toHaveBeenCalled()
    expect(deriveChatView(loadedSnapshot())).toMatchObject({
      intro: false,
      loadingSession: false,
      routeSessionMismatch: false,
      threadLoading: undefined
    })

    // Connection switch: beginGatewaySwitch wipes selection/runtime/messages
    // and the session lists; the route deliberately stays on /:sid.
    activeSessionIdRef.current = null
    selectedStoredSessionIdRef.current = null
    rerender(
      <Harness
        {...base}
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="closed"
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    expect(resumeSession).not.toHaveBeenCalled()

    const wipedSnapshot: ChatSnapshot = {
      activeSessionId: null,
      contextSwitching: false,
      freshDraftReady: false,
      knownHistory: false,
      messages: [],
      resumeExhaustedSessionId: null,
      routedSessionId: 'session-a',
      selectedSessionId: null,
      sessions: [],
      transcriptStoredSessionId: null
    }
    // While the new gateway is still dialing: a loader over the preserved
    // route — never the new-chat splash, never a blank pane.
    expect(deriveChatView(wipedSnapshot)).toMatchObject({
      intro: false,
      loadingSession: true,
      routeSessionMismatch: true,
      threadLoading: 'session',
      visibleMessages: []
    })
    // Same frame after the refreshed session list lands the row again.
    expect(deriveChatView({ ...wipedSnapshot, knownHistory: true, sessions: [SESSION_ROW] })).toMatchObject({
      intro: false,
      loadingSession: true,
      threadLoading: 'session'
    })

    // The new gateway opens: the routed session re-attaches.
    rerender(
      <Harness
        {...base}
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId={null}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(resumeSession).toHaveBeenCalledWith('session-a', true)

    // Resume landed (same-backend switch / SSH reconnect): the transcript is
    // back, byte-identical ids, and the surface derives fully loaded.
    activeSessionIdRef.current = 'runtime-a'
    rerender(
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    const landed = deriveChatView(loadedSnapshot())
    expect(landed).toMatchObject({
      intro: false,
      loadingSession: false,
      routeSessionMismatch: false,
      threadLoading: undefined
    })
    expect(landed.visibleMessages.map(m => m.id)).toEqual(['u1', 'a1'])
    expect(resumeSession).toHaveBeenCalledTimes(1)
    expect(startFreshSessionDraft).not.toHaveBeenCalled()
  })

  it('survives repeated connection switches without losing the loaded thread (#151652)', () => {
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-a' }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-a' }
    const creatingSessionRef: MutableRefObject<boolean> = { current: false }
    const runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>> = {
      current: new Map([['session-a', 'runtime-a']])
    }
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
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )

    for (let cycle = 0; cycle < 2; cycle += 1) {
      // Switch wipe: selection/runtime nulled, gateway closed, route kept.
      activeSessionIdRef.current = null
      selectedStoredSessionIdRef.current = null
      rerender(
        <Harness
          {...base}
          activeSessionId={null}
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="closed"
          selectedStoredSessionId={null}
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      expect(resumeSession).toHaveBeenCalledTimes(cycle)
      expect(
        deriveChatView(
          loadedSnapshot({
            activeSessionId: null,
            knownHistory: false,
            messages: [],
            selectedSessionId: null,
            sessions: [],
            transcriptStoredSessionId: null
          })
        )
      ).toMatchObject({ intro: false, loadingSession: true, threadLoading: 'session' })

      // New gateway opens: exactly one re-attach resume per switch.
      rerender(
        <Harness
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

      // Landed again: same thread, same ids, no convergence to /new.
      activeSessionIdRef.current = 'runtime-a'
      rerender(
        <Harness
          {...base}
          activeSessionId="runtime-a"
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="open"
          selectedStoredSessionId="session-a"
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      const landed = deriveChatView(loadedSnapshot())
      expect(landed.visibleMessages.map(m => m.id)).toEqual(['u1', 'a1'])
      expect(landed.loadingSession).toBe(false)
      expect(resumeSession).toHaveBeenCalledTimes(cycle + 1)
    }

    expect(startFreshSessionDraft).not.toHaveBeenCalled()
  })

  it('keeps the loaded thread on screen through a transient disconnect and resumes on reconnect (#151652)', () => {
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-a' }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-a' }
    const creatingSessionRef: MutableRefObject<boolean> = { current: false }
    const runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>> = {
      current: new Map([['session-a', 'runtime-a']])
    }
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
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    expect(resumeSession).not.toHaveBeenCalled()

    // Two transient flaps (sleep/wake, WS drop): no switch wipe runs, so
    // selection, runtime and the loaded messages all survive the closed
    // gateway, and the thread must stay derived-visible the whole time.
    for (let flap = 0; flap < 2; flap += 1) {
      rerender(
        <Harness
          {...base}
          activeSessionId="runtime-a"
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="closed"
          selectedStoredSessionId="session-a"
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      const duringOutage = deriveChatView(loadedSnapshot())
      expect(duringOutage).toMatchObject({
        intro: false,
        loadingSession: false,
        routeSessionMismatch: false,
        threadLoading: undefined
      })
      // Not suppressed, not copied: the very messages already on screen.
      expect(duringOutage.visibleMessages).toBe(LOADED_MESSAGES)
      expect(resumeSession).toHaveBeenCalledTimes(flap)

      // Reconnect: one re-resume per reopen (the cached runtime may be
      // stale server-side), then quiet again once it lands.
      rerender(
        <Harness
          {...base}
          activeSessionId="runtime-a"
          activeSessionIdRef={activeSessionIdRef}
          gatewayState="open"
          selectedStoredSessionId="session-a"
          selectedStoredSessionIdRef={selectedStoredSessionIdRef}
        />
      )
      expect(resumeSession).toHaveBeenCalledTimes(flap + 1)
      expect(resumeSession).toHaveBeenLastCalledWith('session-a', true)
    }

    expect(deriveChatView(loadedSnapshot()).visibleMessages.map(m => m.id)).toEqual(['u1', 'a1'])
    expect(startFreshSessionDraft).not.toHaveBeenCalled()
  })

  it('recovers from a failed reconnect resume via bounded retry without blanking the loaded thread (#151652)', () => {
    vi.useFakeTimers()
    const activeSessionIdRef: MutableRefObject<null | string> = { current: 'runtime-a' }
    const selectedStoredSessionIdRef: MutableRefObject<null | string> = { current: 'session-a' }
    const creatingSessionRef: MutableRefObject<boolean> = { current: false }
    const runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>> = {
      current: new Map([['session-a', 'runtime-a']])
    }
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
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="closed"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )

    // Reconnect: the re-resume dispatches...
    rerender(
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    expect(resumeSession).toHaveBeenCalledTimes(1)

    // ...and fails terminally: the runtime binding drops, the failure latch
    // arms, but selection and the loaded messages stay put. Through the
    // whole backoff the chat must keep showing its thread — no loader swap,
    // no splash, no message loss.
    activeSessionIdRef.current = null
    rerender(
      <Harness
        {...base}
        activeSessionId={null}
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        resumeFailedSessionId="session-a"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    const duringBackoff = deriveChatView(loadedSnapshot({ activeSessionId: null }))
    expect(duringBackoff).toMatchObject({
      intro: false,
      loadingSession: false,
      routeSessionMismatch: false,
      threadLoading: undefined
    })
    expect(duringBackoff.visibleMessages).toBe(LOADED_MESSAGES)
    expect(resumeSession).toHaveBeenCalledTimes(1)

    // Bounded retry (first backoff step, 1s) re-dispatches the resume.
    act(() => {
      vi.advanceTimersByTime(1_000)
    })
    expect(resumeSession).toHaveBeenCalledTimes(2)
    expect(resumeSession).toHaveBeenLastCalledWith('session-a', true)

    // It lands: runtime rebinds, failure latch clears, thread untouched.
    activeSessionIdRef.current = 'runtime-a'
    rerender(
      <Harness
        {...base}
        activeSessionId="runtime-a"
        activeSessionIdRef={activeSessionIdRef}
        gatewayState="open"
        selectedStoredSessionId="session-a"
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    const recovered = deriveChatView(loadedSnapshot())
    expect(recovered.visibleMessages.map(m => m.id)).toEqual(['u1', 'a1'])
    expect(recovered.loadingSession).toBe(false)
    expect(startFreshSessionDraft).not.toHaveBeenCalled()
  })

  it('derives the loading empty states without flashing a splash or an empty transcript (#151652)', () => {
    // Routed session the list knows has history, transcript not yet arrived:
    // loader stays up, intro stays off.
    expect(deriveChatView(loadedSnapshot({ messages: [] }))).toMatchObject({
      intro: false,
      loadingSession: true,
      routeSessionMismatch: false,
      threadLoading: 'session',
      visibleMessages: []
    })

    // Brand-new routed draft once its runtime is bound: empty on purpose,
    // no loader, and still no splash (a routed view owns the surface).
    expect(deriveChatView(loadedSnapshot({ knownHistory: false, messages: [] }))).toMatchObject({
      intro: false,
      loadingSession: false,
      routeSessionMismatch: false,
      threadLoading: undefined,
      visibleMessages: []
    })

    // Genuinely exhausted resume on a routed session: the loader gives way
    // to the explicit error surface — never the splash, never a spinner.
    expect(
      deriveChatView(
        loadedSnapshot({
          activeSessionId: null,
          messages: [],
          resumeExhaustedSessionId: 'session-a',
          selectedSessionId: null,
          transcriptStoredSessionId: null
        })
      )
    ).toMatchObject({ intro: false, loadingSession: false })

    // The intended empty state: a fresh /new draft. Splash on, loader off —
    // this is the ONLY empty state allowed to splash.
    expect(
      deriveChatView({
        activeSessionId: null,
        contextSwitching: false,
        freshDraftReady: true,
        knownHistory: false,
        messages: [],
        resumeExhaustedSessionId: null,
        routedSessionId: null,
        selectedSessionId: null,
        sessions: [],
        transcriptStoredSessionId: null
      })
    ).toMatchObject({
      intro: true,
      loadingSession: false,
      routeSessionMismatch: false,
      threadLoading: undefined,
      visibleMessages: []
    })
  })
})
