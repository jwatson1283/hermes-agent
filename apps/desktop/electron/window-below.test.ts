import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  type EnumeratedWindow,
  enumerateWindowsFrontToBack,
  enumerationFailed,
  enumerationFailureNote,
  getWindowsFailureReason,
  type GetWindowsLoader,
  type GetWindowsModule,
  loadGetWindows,
  pickWindowBelow,
  readWindowBelow,
  resolveOutsideAsar,
  type WindowBelowUnavailable
} from './window-below'

const win = (pid: number, x = 0, y = 0, width = 800, height = 600, app = `app-${pid}`): EnumeratedWindow => ({
  app,
  bounds: { x, y, width, height },
  id: pid * 10,
  pid,
  title: `${app} window`
})

const SELF_PID = 42
const SELF_BOUNDS = { x: 100, y: 100, width: 800, height: 600 }

describe('pickWindowBelow', () => {
  it('picks the first overlapping window behind ours in z-order', () => {
    const chrome = win(1, 120, 120)
    const spotify = win(2, 130, 130)

    const { below, frontmost } = pickWindowBelow([win(SELF_PID, 100, 100), chrome, spotify], SELF_PID, SELF_BOUNDS)

    expect(below).toBe(chrome)
    expect(frontmost).toBe(chrome)
  })

  it('skips windows behind ours that do not overlap', () => {
    const elsewhere = win(1, 5000, 5000)
    const covered = win(2, 200, 200)

    const { below } = pickWindowBelow([win(SELF_PID, 100, 100), elsewhere, covered], SELF_PID, SELF_BOUNDS)

    expect(below).toBe(covered)
  })

  it('skips our own other windows (same pid) while walking down', () => {
    const secondHermesWindow = win(SELF_PID, 150, 150)
    const target = win(7, 160, 160)

    const { below } = pickWindowBelow([win(SELF_PID, 100, 100), secondHermesWindow, target], SELF_PID, SELF_BOUNDS)

    expect(below).toBe(target)
  })

  it('reports frontmost even when nothing overlaps', () => {
    const elsewhere = win(1, 5000, 5000)

    const { below, frontmost } = pickWindowBelow([win(SELF_PID, 100, 100), elsewhere], SELF_PID, SELF_BOUNDS)

    expect(below).toBeNull()
    expect(frontmost).toBe(elsewhere)
  })

  it('windows in front of ours are never "below", even overlapping', () => {
    const inFront = win(3, 110, 110)
    const behind = win(4, 120, 120)

    const { below, frontmost } = pickWindowBelow([inFront, win(SELF_PID, 100, 100), behind], SELF_PID, SELF_BOUNDS)

    expect(below).toBe(behind)
    expect(frontmost).toBe(inFront)
  })

  it('falls back to overlap-only when our own window is not in the list', () => {
    // macOS omits windows the enumerator cannot see; still answer usefully.
    const chrome = win(1, 120, 120)
    const { below } = pickWindowBelow([chrome], SELF_PID, SELF_BOUNDS)

    expect(below).toBe(chrome)
  })

  it('returns nulls for an empty enumeration', () => {
    const { below, frontmost } = pickWindowBelow([], SELF_PID, SELF_BOUNDS)

    expect(below).toBeNull()
    expect(frontmost).toBeNull()
  })

  it('edge-adjacent bounds do not count as overlap', () => {
    const adjacent = win(1, 900, 100) // starts exactly at our right edge

    const { below } = pickWindowBelow([win(SELF_PID, 100, 100), adjacent], SELF_PID, SELF_BOUNDS)

    expect(below).toBeNull()
  })
})

describe('enumerationFailureNote', () => {
  it('tells a Wayland user the session is the problem', () => {
    for (const env of [{ XDG_SESSION_TYPE: 'wayland' }, { WAYLAND_DISPLAY: 'wayland-0' }]) {
      expect(enumerationFailureNote('linux', env)).toMatch(/Wayland/)
    }
  })

  // Hyprland is asked over its own IPC, so the X11 tooling advice would be a
  // wrong turn — reaching here means the compositor didn't answer.
  it('points a Hyprland user at their compositor, not at xprop', () => {
    const note = enumerationFailureNote('linux', { HYPRLAND_INSTANCE_SIGNATURE: 'abc', XDG_SESSION_TYPE: 'wayland' })

    expect(note).toMatch(/Hyprland/)
    expect(note).not.toMatch(/xprop|X11\/Xorg/)
  })

  it('tells an X11 user which commands are missing', () => {
    const note = enumerationFailureNote('linux', { XDG_SESSION_TYPE: 'x11', DISPLAY: ':0' })

    expect(note).toMatch(/xprop/)
    expect(note).not.toMatch(/Wayland/)
  })

  // XWayland can still answer through xprop, so the fix is the tooling, not
  // switching session type.
  it('treats Wayland with an X display as X11', () => {
    const note = enumerationFailureNote('linux', { WAYLAND_DISPLAY: 'wayland-0', DISPLAY: ':0' })

    expect(note).toMatch(/xprop/)
    expect(note).not.toMatch(/Wayland/)
  })

  it('does not offer Linux advice on other platforms', () => {
    for (const platform of ['darwin', 'win32']) {
      const note = enumerationFailureNote(platform, {})

      expect(note).not.toMatch(/xprop|Wayland/)
      expect(note.length).toBeGreaterThan(0)
    }
  })

  // The macOS/Windows note used to be one fixed sentence, so a real report came
  // back saying only "could not enumerate windows on this system" — the module
  // failing to load, the helper failing to spawn, and the OS answering with
  // nothing are three different fixes and all three said that.
  it('carries the enumerator\u2019s own reason where there is no environmental fork', () => {
    for (const platform of ['darwin', 'win32']) {
      expect(enumerationFailureNote(platform, {}, 'the helper failed: spawn EACCES')).toMatch(/spawn EACCES/)
    }
  })

  // Linux's notes name the fix (change session type, install xprop); the raw
  // exception underneath would only bury it.
  it('keeps the actionable Linux advice instead of the raw reason', () => {
    const note = enumerationFailureNote('linux', { XDG_SESSION_TYPE: 'x11', DISPLAY: ':0' }, 'ENOENT')

    expect(note).toMatch(/xprop/)
    expect(note).not.toMatch(/ENOENT/)
  })
})

describe('getWindowsFailureReason', () => {
  it('explains the native binding gap on Windows ARM64 without discarding the failure', () => {
    for (const detail of [
      'module missing',
      'binding failed to load',
      'the window enumerator returned no window list'
    ]) {
      const reason = getWindowsFailureReason(detail, 'win32', 'arm64')

      expect(reason).toContain(detail)
      expect(reason).toMatch(/win32-arm64/)
      expect(reason).toMatch(/native binding/)
      expect(reason).toMatch(/x64/)
      expect(enumerationFailureNote('win32', {}, reason)).toContain(reason)

      for (const [platform, arch] of [
        ['win32', 'x64'],
        ['darwin', 'arm64'],
        ['linux', 'arm64']
      ]) {
        expect(getWindowsFailureReason(detail, platform, arch)).toBe(detail)
      }
    }
  })
})

describe('resolveOutsideAsar', () => {
  // The helper binary get-windows execs cannot run from inside the archive
  // (execFile on a path through app.asar fails ENOTDIR), so the import must
  // land on the unpacked copy electron-builder ships beside it.
  it('redirects a packaged specifier into app.asar.unpacked', () => {
    expect(
      resolveOutsideAsar(
        'file:///Applications/Hermes.app/Contents/Resources/app.asar/dist/node_modules/get-windows/index.js'
      )
    ).toBe(
      'file:///Applications/Hermes.app/Contents/Resources/app.asar.unpacked/dist/node_modules/get-windows/index.js'
    )
  })

  // The staged specifier is built with path.join, so on Windows the archive
  // segment is delimited by backslashes, not the slashes a file: URL has.
  it('redirects a Windows packaged path built with backslashes', () => {
    expect(
      resolveOutsideAsar(
        'C:\\Users\\me\\AppData\\Local\\Hermes\\resources\\app.asar\\dist\\node_modules\\get-windows\\index.js'
      )
    ).toBe(
      'C:\\Users\\me\\AppData\\Local\\Hermes\\resources\\app.asar.unpacked\\dist\\node_modules\\get-windows\\index.js'
    )
  })

  // Only the exact archive segment counts — a directory that merely starts
  // with the name must not be rewritten, and a dev tree has nothing to rewrite.
  it('requires app.asar to be a complete path segment', () => {
    for (const untouched of [
      'file:///opt/app.asar-tools/node_modules/get-windows/index.js',
      'file:///Users/dev/hermes-agent/node_modules/get-windows/index.js'
    ]) {
      expect(resolveOutsideAsar(untouched)).toBe(untouched)
    }
  })
})

// The optional helper is allowed to be absent, and the tool that depends on it
// is allowed to be unavailable — what is NOT allowed is the app failing. An
// interrupted install (#90829) can leave no package at all, a package without
// its macOS helper, or one whose staged copy will not import, and none of those
// may surface as a rejected promise in main.
describe('read_window_below without a usable get-windows', () => {
  const WINDOW = {
    bounds: { height: 600, width: 800, x: 120, y: 120 },
    id: 7,
    owner: { name: 'Safari', processId: 1 },
    title: 'Safari window'
  }

  /** Nothing staged and nothing resolvable: the interrupted-install shape. */
  const missingInstall = (): GetWindowsLoader => ({
    appPath: () => '/Applications/Hermes.app/Contents/Resources/app.asar',
    exists: () => false,
    importModule: async specifier => {
      throw new Error(`Cannot find package 'get-windows' imported from ${specifier}`)
    },
    resolve: () => {
      throw new Error("Cannot find package 'get-windows'")
    }
  })

  const answering = (openWindows: GetWindowsModule['openWindows']): GetWindowsLoader => ({
    ...missingInstall(),
    importModule: async () => ({ openWindows }),
    resolve: () => 'file:///Users/me/hermes-agent/node_modules/get-windows/index.js'
  })

  // readWindowBelow asks Hyprland first when it is the compositor; these cases
  // are about the get-windows path, so keep the session from looking like it.
  beforeEach(() => vi.stubEnv('HYPRLAND_INSTANCE_SIGNATURE', ''))

  afterEach(() => vi.unstubAllEnvs())

  it('resolves the load to a reason instead of rejecting', async () => {
    const loaded = await loadGetWindows(missingInstall())

    expect(enumerationFailed(loaded)).toBe(true)
    const { reason } = loaded as { reason: string }
    expect(reason).toMatch(/the get-windows module could not be loaded/)
    // Both copies it tried, because they fail for different reasons and the
    // user fixes them differently.
    expect(reason).toMatch(/staged copy: not staged in this build/)
    expect(reason).toMatch(/node_modules copy: Cannot find package 'get-windows'/)
  })

  it('answers read_window_below with that reason, never an exception', async () => {
    const result = await readWindowBelow(SELF_PID, SELF_BOUNDS, true, missingInstall())
    const unavailable = result as WindowBelowUnavailable

    expect('error' in result).toBe(true)
    expect('window' in result).toBe(false)
    expect(unavailable.platform).toBe(process.platform)
    expect(unavailable.error.length).toBeGreaterThan(0)

    // Linux swaps the raw reason for the session-level fix; the other platforms
    // have no such fork and carry the module's own words through.
    if (process.platform !== 'linux') {
      expect(unavailable.error).toMatch(/get-windows module could not be loaded/)
    }
  })

  it('keeps the tool when only the staged copy will not import', async () => {
    // A half-extracted staged tree with a healthy installed package: losing the
    // preferred copy must cost the staged fallback, not the feature.
    const loader: GetWindowsLoader = {
      appPath: () => '/Applications/Hermes.app/Contents/Resources/app.asar',
      exists: () => true,
      importModule: async specifier => {
        if (specifier.includes('app.asar')) {
          throw new Error('ENOENT: app.asar/dist/node_modules/get-windows/index.js')
        }

        return { openWindows: async () => [WINDOW] }
      },
      resolve: () => 'file:///Users/me/hermes-agent/node_modules/get-windows/index.js'
    }

    const result = await readWindowBelow(SELF_PID, SELF_BOUNDS, true, loader)

    expect(result).not.toHaveProperty('error')
    expect((result as { window: unknown }).window).toMatchObject({ app: 'Safari', title: 'Safari window' })
  })

  it('reports a helper that cannot spawn as the failure, not a crash', async () => {
    // macOS with the package present but its `main` binary missing or
    // non-executable: the import succeeds and openWindows throws.
    const loader = answering(async () => {
      throw new Error('spawn /Applications/Hermes.app/main EACCES')
    })

    const windows = await enumerateWindowsFrontToBack(SELF_PID, true, loader)

    expect(enumerationFailed(windows)).toBe(true)
    expect((windows as { reason: string }).reason).toMatch(/enumerator failed: .*EACCES/)
  })

  it('treats an empty screen as a real answer rather than unavailable', async () => {
    const result = await readWindowBelow(SELF_PID, SELF_BOUNDS, true, answering(async () => []))

    expect(result).not.toHaveProperty('error')
    expect((result as { window: unknown }).window).toBeNull()
  })
})
