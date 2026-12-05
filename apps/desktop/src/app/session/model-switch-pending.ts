import { useCallback, useSyncExternalStore } from 'react'

/**
 * In-flight model switches, counted per session id.
 *
 * Why a module store instead of hook state: the pick is made inside whichever
 * `useModelControls` instance a surface wired (wiring.tsx for the primary
 * composer, session-tile.tsx for a tile, the overlay), but the busy indicator
 * belongs to the pill, which renders in a different tree (`ChatView` →
 * `useChatBarState` → `ModelPill`). Those trees share no provider, so a
 * hook-local boolean would light up the wrong pill or none at all.
 *
 * Counted, not boolean: rapid picks overlap — the ledger supersedes the older
 * pick, but its request still settles — and the pill must stay busy until the
 * LAST request resolves. Every `begin` must pair with its release exactly once;
 * `selectModel` releases in a `finally` so no exit path (applied, deferred,
 * confirm_required, superseded, thrown) can strand a permanent spinner.
 */
const inFlight = new Map<string, number>()
const listeners = new Set<() => void>()

function emit() {
  for (const listener of listeners) {
    listener()
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)

  return () => {
    listeners.delete(listener)
  }
}

/** Marks a switch for `sessionId` as in flight. Returns the idempotent release. */
export function beginModelSwitchPending(sessionId: string): () => void {
  inFlight.set(sessionId, (inFlight.get(sessionId) ?? 0) + 1)
  emit()

  let released = false

  return () => {
    if (released) {
      return
    }

    released = true

    const remaining = (inFlight.get(sessionId) ?? 1) - 1

    if (remaining > 0) {
      inFlight.set(sessionId, remaining)
    } else {
      inFlight.delete(sessionId)
    }

    emit()
  }
}

export function isModelSwitchPending(sessionId: null | string | undefined): boolean {
  return Boolean(sessionId && inFlight.has(sessionId))
}

/** Reactive read for the pill: re-renders only when THIS session's flag flips. */
export function useModelSwitchPending(sessionId: null | string | undefined): boolean {
  const getSnapshot = useCallback(() => isModelSwitchPending(sessionId), [sessionId])

  return useSyncExternalStore(subscribe, getSnapshot, () => false)
}
