import { act, renderHook } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { beginModelSwitchPending, isModelSwitchPending, useModelSwitchPending } from './model-switch-pending'

describe('model-switch-pending', () => {
  it('reports in flight only for the session that began the switch', () => {
    const release = beginModelSwitchPending('session-a')

    expect(isModelSwitchPending('session-a')).toBe(true)
    expect(isModelSwitchPending('session-b')).toBe(false)
    expect(isModelSwitchPending(null)).toBe(false)
    expect(isModelSwitchPending(undefined)).toBe(false)

    release()

    expect(isModelSwitchPending('session-a')).toBe(false)
  })

  // The ledger supersedes an older pick, but its request still settles. A
  // boolean flag would clear on the FIRST settlement and un-spin a pill whose
  // newer switch is still on the wire.
  it('stays busy until the last overlapping switch settles', () => {
    const releaseFirst = beginModelSwitchPending('session-a')
    const releaseSecond = beginModelSwitchPending('session-a')

    releaseFirst()

    expect(isModelSwitchPending('session-a')).toBe(true)

    releaseSecond()

    expect(isModelSwitchPending('session-a')).toBe(false)
  })

  it('ignores a double release', () => {
    const releaseFirst = beginModelSwitchPending('session-a')
    const releaseSecond = beginModelSwitchPending('session-a')

    releaseFirst()
    releaseFirst()

    expect(isModelSwitchPending('session-a')).toBe(true)

    releaseSecond()
    releaseSecond()

    expect(isModelSwitchPending('session-a')).toBe(false)
  })

  it('re-renders the subscribed pill on begin and on release', () => {
    const { result } = renderHook(() => useModelSwitchPending('session-a'))

    expect(result.current).toBe(false)

    let release = () => {}

    act(() => {
      release = beginModelSwitchPending('session-a')
    })

    expect(result.current).toBe(true)

    act(() => {
      release()
    })

    expect(result.current).toBe(false)
  })

  it('does not re-render a pill watching another session', () => {
    let renders = 0

    renderHook(() => {
      renders += 1

      return useModelSwitchPending('session-b')
    })

    const baseline = renders
    const release = beginModelSwitchPending('session-a')

    release()

    expect(renders).toBe(baseline)
  })
})
