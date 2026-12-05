import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { atom } from 'nanostores'
import { useContext } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { ChatBarState } from '@/app/chat/composer/types'
import { type SessionView, SessionViewProvider } from '@/app/chat/session-view'
import { beginModelSwitchPending } from '@/app/session/model-switch-pending'
import { ModelMenuCloseContext } from '@/app/shell/model-menu-panel'
import { registry } from '@/contrib/registry'
import { BUNDLED_LOCALES, I18nProvider, resolveTranslations, TRANSLATIONS } from '@/i18n'
import { formatModelPillLabel } from '@/lib/model-status-label'
import {
  $activeSessionId,
  $currentModel,
  setCurrentFastMode,
  setCurrentModel,
  setCurrentModelSource,
  setCurrentServiceTier
} from '@/store/session'

import { COMPOSER_AREAS, type ComposerModelPillContext, type ComposerModelPillProvider } from './contrib'
import { requestModelMenuToggle } from './focus'
import { ModelPill } from './model-pill'
import { RICH_INPUT_SLOT } from './rich-editor'

const modelState = (over: Partial<ChatBarState['model']> = {}): ChatBarState['model'] => ({
  canSwitch: true,
  model: 'gpt-6',
  provider: 'openai',
  ...over
})

afterEach(() => {
  cleanup()
  $activeSessionId.set(null)
  setCurrentFastMode(false)
  setCurrentModel('')
  setCurrentModelSource('')
  setCurrentServiceTier('')
})

// #62055: a manual composer pick is sticky and silently overrides the
// Settings → Model default for every NEW chat. The pill must say so.
describe('ModelPill pinned-override badge', () => {
  it('shows the pin dot on a draft running a manual pick', () => {
    setCurrentModel('deepseek/deepseek-v4-flash')
    setCurrentModelSource('manual')
    $activeSessionId.set(null)

    render(<ModelPill disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />)

    expect(screen.getByTestId('model-pinned-dot')).toBeTruthy()
  })

  it('stays quiet when the composer reflects the profile default', () => {
    setCurrentModel('google/gemma-4-26b-a4b-it:free')
    setCurrentModelSource('default')
    $activeSessionId.set(null)

    render(<ModelPill disabled={false} model={modelState()} />)

    expect(screen.queryByTestId('model-pinned-dot')).toBeNull()
  })

  it('stays quiet on a live session (footer shows that session, not the pin)', () => {
    setCurrentModel('deepseek/deepseek-v4-flash')
    setCurrentModelSource('manual')
    $activeSessionId.set('live-1')

    render(<ModelPill disabled={false} model={modelState()} />)

    expect(screen.queryByTestId('model-pinned-dot')).toBeNull()
  })

  it('is exercised in both render paths', () => {
    setCurrentModel('deepseek/deepseek-v4-flash')
    setCurrentModelSource('manual')
    $activeSessionId.set(null)

    // Fallback (no live menu) path.
    const { unmount } = render(
      <ModelPill disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />
    )

    expect(screen.getByTestId('model-pinned-dot')).toBeTruthy()
    unmount()

    // Live-menu (dropdown) path.
    render(
      <ModelPill
        disabled={false}
        model={modelState({ model: 'deepseek/deepseek-v4-flash', modelMenuContent: <div /> })}
      />
    )
    expect(screen.getByTestId('model-pinned-dot')).toBeTruthy()
    expect($currentModel.get()).toBe('deepseek/deepseek-v4-flash')
  })
})

function MenuChoice() {
  const close = useContext(ModelMenuCloseContext)

  return <button onClick={() => close?.()}>Choose model</button>
}

it('returns to the exact caret or backward selection after the model menu closes', async () => {
  const surface = document.createElement('div')
  surface.dataset.composerTarget = 'main'
  const editor = document.createElement('div')
  editor.dataset.slot = RICH_INPUT_SLOT
  editor.contentEditable = 'true'
  editor.tabIndex = 0
  editor.textContent = 'before and after'
  surface.append(editor)
  document.body.append(surface)

  try {
    render(<ModelPill disabled={false} model={modelState({ modelMenuContent: <MenuChoice /> })} />)

    for (const [anchor, focus] of [
      [3, 3],
      [10, 4]
    ]) {
      editor.focus()
      window.getSelection()!.setBaseAndExtent(editor.firstChild!, anchor, editor.firstChild!, focus)
      await act(async () => {
        requestModelMenuToggle()
        await new Promise(resolve => setTimeout(resolve, 0))
      })
      const choice = await screen.findByText('Choose model')
      choice.focus()
      window.getSelection()!.removeAllRanges()
      fireEvent.click(choice)
      await waitFor(() => expect(document.activeElement).toBe(editor))
      expect(window.getSelection()!.anchorOffset).toBe(anchor)
      expect(window.getSelection()!.focusOffset).toBe(focus)
    }
  } finally {
    surface.remove()
  }
})

describe('ModelPill per-surface model label', () => {
  it('shows the chat-bar model even when the primary global differs', () => {
    setCurrentModel('primary/model')
    $activeSessionId.set('primary-runtime')

    const tileView: SessionView = {
      kind: 'tile',
      $awaitingResponse: atom(false),
      $busy: atom(false),
      $cwd: atom(''),
      $fast: atom(false),
      $lastVisibleIsUser: atom(false),
      $messages: atom([]),
      $messagesEmpty: atom(true),
      $model: atom('tile/claude-sonnet'),
      $provider: atom('anthropic'),
      $reasoningEffort: atom('high'),
      $reasoningEffortPending: atom(false),
      $reasoningEffortWire: atom(''),
      $runtimeId: atom('tile-runtime'),
      $storedId: atom('stored-tile'),
      $transcriptStoredId: atom('stored-tile'),
      $turnStartedAt: atom<number | null>(null)
    }

    render(
      <SessionViewProvider value={tileView}>
        <ModelPill
          disabled={false}
          model={modelState({ model: 'tile/claude-sonnet', provider: 'anthropic', modelMenuContent: <div /> })}
        />
      </SessionViewProvider>
    )

    expect(screen.getByText('Sonnet')).toBeTruthy()
    expect(screen.queryByText(/primary/i)).toBeNull()
  })
})

// #49340: long model names ("DeepSeek V4 Flash · Med") were truncated with a
// finite `max-w-*` cap even when the composer row had room to spare. The pill
// now sizes to its content and only gives width back (shrink + min-w-0) under
// real space pressure, so the label never clips unless the row is actually
// out of room.
describe('ModelPill width', () => {
  it('imposes no finite width cap on the label', () => {
    setCurrentModel('deepseek/deepseek-v4-flash')
    $activeSessionId.set(null)

    render(<ModelPill disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />)

    const pill = screen.getByRole('button')
    expect(pill.className).not.toMatch(/\bmax-w-/)
    // The squeeze path (collapse stages) still has to work: the pill must keep
    // yielding width, not overflow the composer row.
    expect(pill.className).toMatch(/\bmin-w-0\b/)
    expect(pill.className).toMatch(/\bshrink\b/)
  })
})

// The `composer.modelPill` slot: a provider may override the pill's LABEL
// (compact reasoning label, custom naming) while the pill keeps its chrome,
// pin dot, and menu. A declining provider leaves the core label untouched.
describe('ModelPill label providers', () => {
  const disposers: Array<() => void> = []

  afterEach(() => {
    disposers.splice(0).forEach(dispose => dispose())
  })

  const register = (label: ComposerModelPillProvider['label'], id = 'pill-label') =>
    disposers.push(
      registry.register({
        area: COMPOSER_AREAS.modelPill,
        data: { label } satisfies ComposerModelPillProvider,
        id,
        source: 'disk'
      })
    )

  it('renders a provider-supplied label, and the core label once the provider declines', () => {
    setCurrentModel('deepseek/deepseek-v4-flash')

    const label = vi.fn(
      ({ model, reasoningEffort }: ComposerModelPillContext) => `${model} · ${reasoningEffort || 'none'}`
    )

    register(label)

    const { unmount } = render(
      <ModelPill disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />
    )

    expect(screen.getByText('deepseek/deepseek-v4-flash · none')).toBeTruthy()
    expect(label).toHaveBeenCalled()
    unmount()

    // Floating-composer (compact) mode renders only the chevron: providers are
    // not consulted at all (the chevron has no text to leak, so only the spy
    // proves the skip).
    label.mockClear()

    const compactRender = render(
      <ModelPill compact disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />
    )

    expect(label).not.toHaveBeenCalled()
    compactRender.unmount()

    // Declining provider: the override text is gone, the core label is back.
    disposers.splice(0).forEach(dispose => dispose())
    register(() => null)

    render(<ModelPill disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />)

    expect(screen.queryByText(/· none/)).toBeNull()
    expect(screen.getByText(formatModelPillLabel('deepseek/deepseek-v4-flash', { fastMode: false }))).toBeTruthy()
  })

  it('falls through on throw and on a non-string return; the first string wins and later providers are not asked', () => {
    setCurrentModel('deepseek/deepseek-v4-flash')

    register(() => {
      throw new Error('broken provider')
    }, 'broken')
    // A non-string (object/array/number) is not a label: rendering it would
    // throw inside ModelPill (no error boundary there) and blank the composer.
    register(() => ({ text: 'object label' }) as unknown as string, 'wrong-type')
    register(() => 'first wins', 'first')
    const second = vi.fn(() => 'second loses')
    register(second, 'second')

    render(<ModelPill disabled={false} model={modelState({ model: 'deepseek/deepseek-v4-flash' })} />)

    expect(screen.getByText('first wins')).toBeTruthy()
    expect(second).not.toHaveBeenCalled()
  })
})

describe('ModelPill speed-tier gating', () => {
  it('omits Ultrafast when a live session reports fast=false for an unsupported model', () => {
    $activeSessionId.set('live-gemini')
    setCurrentFastMode(false)
    setCurrentServiceTier('ultrafast')

    render(<ModelPill disabled={false} model={modelState({ model: 'gemini-4-neon', provider: 'gemini' })} />)

    expect(screen.getByText('Gemini 4 Neon')).toBeTruthy()
    expect(screen.queryByText(/Ultrafast/)).toBeNull()
  })

  it('omits Ultrafast on a draft when model capabilities report no ultrafast support', () => {
    $activeSessionId.set(null)
    setCurrentFastMode(true)
    setCurrentServiceTier('ultrafast')

    render(
      <ModelPill
        disabled={false}
        model={modelState({
          model: 'gemini-4-neon',
          provider: 'gemini',
          supportsFast: false,
          supportsUltrafast: false
        })}
      />
    )

    expect(screen.getByText('Gemini 4 Neon')).toBeTruthy()
    expect(screen.queryByText(/Ultrafast/)).toBeNull()
  })

  it('omits Ultrafast on a draft before model capabilities load', () => {
    $activeSessionId.set(null)
    setCurrentFastMode(true)
    setCurrentServiceTier('ultrafast')

    render(<ModelPill disabled={false} model={modelState({ model: 'gemini-4-neon', provider: 'gemini' })} />)

    expect(screen.getByText('Gemini 4 Neon')).toBeTruthy()
    expect(screen.queryByText(/Ultrafast/)).toBeNull()
  })

  it('shows Ultrafast when both fastMode and ultrafast support are true', () => {
    $activeSessionId.set('live-codex')
    setCurrentFastMode(true)
    setCurrentServiceTier('ultrafast')

    render(
      <ModelPill
        disabled={false}
        model={modelState({
          model: 'openai/gpt-6.1-sol',
          provider: 'openai-codex',
          supportsFast: true,
          supportsUltrafast: true
        })}
      />
    )

    expect(screen.getByText('GPT-6.1-sol · Ultrafast')).toBeTruthy()
  })
})

// #150011: the pill repaints the picked model optimistically, so without a busy
// signal a slow (or agentless) switch is indistinguishable from a settled one.
const busyCopy = TRANSLATIONS.en.shell.statusbar.modelSwitching

describe('ModelPill model-switch feedback', () => {
  it('spins while a switch is in flight, and stays focusable while it latches', () => {
    $activeSessionId.set('live-1')
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    act(() => {
      release = beginModelSwitchPending('live-1')
    })

    render(<ModelPill disabled={false} model={modelState({ modelMenuContent: <div /> })} />)

    const trigger = screen.getByTestId('model-pill') as HTMLButtonElement

    expect(screen.getByTestId('model-pill-switching')).toBeTruthy()
    // `aria-disabled`, never `disabled`: a native-disabled trigger is out of the
    // tab order and refuses focus, which is what stranded the keyboard after a
    // pick, and it can never show the "Switching model…" tooltip.
    expect(trigger.disabled).toBe(false)
    expect(trigger.getAttribute('aria-disabled')).toBe('true')
    expect(trigger.getAttribute('aria-busy')).toBe('true')

    act(() => {
      release()
    })

    expect(screen.queryByTestId('model-pill-switching')).toBeNull()
    expect((screen.getByTestId('model-pill') as HTMLButtonElement).disabled).toBe(false)
    expect(screen.getByTestId('model-pill').getAttribute('aria-disabled')).toBeNull()
  })

  it('keeps the picked name visible while busy', () => {
    $activeSessionId.set('live-2')
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    act(() => {
      release = beginModelSwitchPending('live-2')
    })

    render(<ModelPill disabled={false} model={modelState({ model: 'grok-4.5', provider: 'xai' })} />)

    expect(screen.getByText(formatModelPillLabel('grok-4.5'))).toBeTruthy()

    act(() => {
      release()
    })
  })

  // M2: the picked name is painted optimistically, but a screen reader cannot
  // see that paint. The busy accessible name has to carry both what is selected
  // and what is happening, and the only live region in the pill must speak the
  // same localized copy as the rest of the shell.
  it('carries the model name and the busy copy in the accessible name', () => {
    $activeSessionId.set('live-3')
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    act(() => {
      release = beginModelSwitchPending('live-3')
    })

    render(
      <ModelPill
        disabled={false}
        model={modelState({ model: 'grok-4.5', provider: 'xai', modelMenuContent: <div /> })}
      />
    )

    const trigger = screen.getByTestId('model-pill')
    const accessibleName = trigger.getAttribute('aria-label') ?? ''

    expect(accessibleName).toContain(formatModelPillLabel('grok-4.5'))
    expect(accessibleName).toContain(busyCopy)

    // `GlyphSpinner` defaults to an English "Loading"; the pill passes the
    // localized string through instead.
    const liveRegion = within(screen.getByTestId('model-pill-switching')).getByRole('status')
    expect(liveRegion.getAttribute('aria-label')).toBe(busyCopy)
    expect(liveRegion.getAttribute('aria-label')).not.toBe('Loading')

    act(() => {
      release()
    })

    // Once the switch settles, the busy copy leaves the name again.
    expect(screen.getByTestId('model-pill').getAttribute('aria-label')).not.toContain(busyCopy)
  })

  it('carries the same busy copy on the fallback path with no live menu', () => {
    $activeSessionId.set('live-4')
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    act(() => {
      release = beginModelSwitchPending('live-4')
    })

    render(<ModelPill disabled={false} model={modelState({ model: 'grok-4.5', provider: 'xai' })} />)

    const trigger = screen.getByTestId('model-pill')
    const accessibleName = trigger.getAttribute('aria-label') ?? ''

    expect(accessibleName).toContain(formatModelPillLabel('grok-4.5'))
    expect(accessibleName).toContain(busyCopy)
    expect(within(screen.getByTestId('model-pill-switching')).getByRole('status').getAttribute('aria-label')).toBe(
      busyCopy
    )

    act(() => {
      release()
    })
  })

  // Acceptance 2, behaviourally: the live region is the only thing a screen
  // reader hears while the switch is in flight, so it has to be rendered from
  // the active locale — the catalog test alone would not catch a component that
  // reads TRANSLATIONS.en instead of the context.
  it.each(BUNDLED_LOCALES.filter(locale => locale !== 'en'))('announces the switch in %s, not English', locale => {
    $activeSessionId.set(`live-${locale}`)
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    act(() => {
      release = beginModelSwitchPending(`live-${locale}`)
    })

    render(
      <I18nProvider configClient={null} initialLocale={locale}>
        <ModelPill
          disabled={false}
          model={modelState({ model: 'grok-4.5', provider: 'xai', modelMenuContent: <div /> })}
        />
      </I18nProvider>
    )

    const copy = resolveTranslations(locale).shell.statusbar.modelSwitching

    expect(copy).not.toBe(busyCopy)
    expect(screen.getByTestId('model-pill').getAttribute('aria-label')).toContain(copy)
    expect(within(screen.getByTestId('model-pill-switching')).getByRole('status').getAttribute('aria-label')).toBe(copy)

    act(() => {
      release()
    })
  })

  // M1: `selectModel` arms the pending flag in the same tick the menu closes,
  // so Radix's onCloseAutoFocus used to run against a natively disabled trigger
  // → `focus()` was a no-op, the menu unmounted, and the keyboard was left on
  // <body> with the next Tab restarting at the top of the window.
  it('hands focus back to the trigger when a keyboard pick closes the menu', async () => {
    $activeSessionId.set('live-5')
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    // Same order as the real pick: arm the flag, then close.
    function PickingChoice() {
      const close = useContext(ModelMenuCloseContext)

      return (
        <button
          onClick={() => {
            release = beginModelSwitchPending('live-5')
            close?.()
          }}
        >
          Pick grok
        </button>
      )
    }

    render(<ModelPill disabled={false} model={modelState({ modelMenuContent: <PickingChoice /> })} />)

    const trigger = screen.getByTestId('model-pill') as HTMLButtonElement
    trigger.focus()

    await act(async () => {
      fireEvent.keyDown(trigger, { key: 'Enter' })
      await new Promise(resolve => setTimeout(resolve, 0))
    })

    const choice = await screen.findByText('Pick grok')
    choice.focus()
    fireEvent.click(choice)

    await waitFor(() => expect(document.activeElement).toBe(trigger))
    expect(trigger.disabled).toBe(false)
    expect(trigger.getAttribute('aria-disabled')).toBe('true')

    act(() => {
      release()
    })
  })

  // The latch still has to hold: the trigger is focusable now, so the close and
  // the next Enter must not reopen the picker before the gateway answers.
  it('does not reopen the picker from the trigger while busy', async () => {
    $activeSessionId.set('live-6')
    setCurrentModel('gpt-6')

    let release: () => void = () => {}

    act(() => {
      release = beginModelSwitchPending('live-6')
    })

    render(<ModelPill disabled={false} model={modelState({ modelMenuContent: <div /> })} />)

    const trigger = screen.getByTestId('model-pill')
    trigger.focus()

    await act(async () => {
      fireEvent.keyDown(trigger, { key: 'Enter' })
      await new Promise(resolve => setTimeout(resolve, 0))
    })

    expect(trigger.getAttribute('aria-expanded')).toBe('false')

    act(() => {
      release()
    })
  })
})
