// Regression suite for sentence-boundary streaming in client-direct TTS (#150010).
//
// The seam under test is the real one: startSpeechStream() → the real
// openClientDirectSpeechSession()/pump() → the real synthesizeSpeechClientDirect()
// → the real cutSentences(). Only provider latency (fetch) and the
// HTMLAudioElement (`Audio`) are faked, so every assertion below describes what
// a listener would hear rather than what a mock was told to report.
//
// The contract this pins, in one place:
//   • exactly one provider request per NEW sentence at each boundary — never the
//     accumulated reply, never the same sentence twice;
//   • sentence n+1 is on the wire before n finishes playing (the lookahead that
//     stops provider time from becoming silence at every boundary);
//   • at most one request in flight, so audible order is still sentence order;
//   • a barge cancels the prefetched request and revokes every blob it created;
//   • conservation: a failed prefetch never cuts audible audio, a partial tail is
//     spoken last, and text arriving during the last chunk is not dropped.
//
// Ordering, not wall-clock: every temporal claim is made against a logical
// counter in the event log (`mark()`), so a loaded CI box cannot turn a
// structural ordering assertion into a flake.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $voicePlayback } from '@/store/voice-playback'

import { clearVoiceClientConfigCache } from './voice-client-direct'
import { startSpeechStream, stopVoicePlayback } from './voice-playback'

// Three plain sentences, each over tts.streaming.min_len (24 chars) so every one
// is cut on its own — i.e. three boundaries the pre-lookahead code paid full
// provider latency for.
const SENTENCES = [
  'The first sentence is long enough to be cut on its own.',
  'The second sentence is also long enough to be cut.',
  'And the third sentence closes the whole reply.'
]

const REPLY = SENTENCES.join(' ')

// Five sentences for the burst arm: same shape, more boundaries back-to-back.
const BURST = [
  'The first sentence is long enough to be cut on its own.',
  'The second sentence is also long enough to be cut.',
  'The third one follows immediately behind the second.',
  'The fourth sentence keeps the burst going without a pause.',
  'The fifth and final sentence closes this rapid burst.'
]

// Defaults chosen so synthesis is shorter than playback: that is the regime where
// lookahead can hide provider time entirely. Arms that need a barge to land
// mid-flight raise `synthMs` instead of racing a sleep.
let synthMs = 120
let playMs = 240
/** 1-based provider request number that must answer HTTP 500 (0 = none). */
let failOnRequest = 0

type EventKind = 'aborted' | 'ended' | 'play-start' | 'request-done' | 'request-start'
type Event = { at: number; kind: EventKind; request: number }

type Request = { index: number; input: string; signal: AbortSignal | null | undefined }

let events: Event[] = []
let requests: Request[] = []
let completed: number[] = []
let aborted: number[] = []
let created: string[] = []
let revoked: string[] = []
let inFlight = 0
let maxInFlight = 0
let cursor = 0

/**
 * Bumped by reset(). A session that a barge settled can still have a provider
 * response or an audio timer in flight; those callbacks carry the generation
 * they were created in and go quiet once a new test starts, so one arm's
 * leftovers can never be mistaken for the next arm's traffic.
 */
let generation = 0
const live = (gen: number) => gen === generation

/**
 * Logical clock. `performance.now()` gets faked or frozen in different
 * environments; a counter incremented per event never does, and the ordering
 * claims in this suite are all "which came first", never "how many ms".
 */
const mark = (kind: EventKind, request: number) => {
  cursor += 1
  events.push({ at: cursor, kind, request })
}

// Provider bytes are sized per request so a blob URL can be traced back to the
// sentence that produced it — that is what makes the playback-order assertion
// possible without reaching inside the session object.
const BLOB_PREFIX = 'blob:tts/#'
const BYTES_BASE = 4_096
const BYTES_STRIDE = 128
const bytesFor = (index: number) => new ArrayBuffer(BYTES_BASE + index * BYTES_STRIDE)
const requestFromBlobUrl = (url: string) => Number(url.slice(BLOB_PREFIX.length))

const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms))

class FakeAudio {
  static instances: FakeAudio[] = []

  paused = false
  src: string
  private gen = generation
  private endedHandlers: Array<() => void> = []
  private timer: ReturnType<typeof setTimeout> | null = null

  constructor(src: string) {
    this.src = src
    FakeAudio.instances.push(this)
  }

  addEventListener(type: string, handler: () => void) {
    if (type === 'ended') {
      this.endedHandlers.push(handler)
    }
  }

  removeEventListener() {}

  load() {}

  pause() {
    this.paused = true

    if (this.timer) {
      clearTimeout(this.timer)
      this.timer = null
    }
  }

  play() {
    this.paused = false

    if (!live(this.gen)) {
      return Promise.resolve()
    }

    mark('play-start', requestFromBlobUrl(this.src))

    // `playMs` stands in for the length of the synthesized audio. A pause() from
    // a barge clears the timer, which is what makes "barged audio never resumes"
    // observable instead of implied.
    this.timer = setTimeout(() => {
      mark('ended', requestFromBlobUrl(this.src))
      this.endedHandlers.forEach(handler => handler())
    }, playMs)

    return Promise.resolve()
  }
}

vi.mock('@/hermes', () => ({
  getApiRequestConnection: () => null,
  getApiRequestProfile: () => null,
  // The relay rung must never be reachable in these arms: reaching it means
  // client-direct was silently skipped, and a green assertion would be a lie.
  speakText: vi.fn(async () => {
    throw new Error('relay path must not be used by the client-direct arms')
  }),
  hermesApi: vi.fn(async () => ({
    ok: true,
    stt: { mode: 'relay' },
    tts: {
      api_key: 'tts-fixture-key',
      base_url: 'http://kokoro.test/v1',
      min_len: 24,
      mode: 'direct',
      model: 'kokoro',
      provider: 'openai',
      speed: 1.25,
      voice: 'af_heart',
      wire: 'openai-speech'
    }
  }))
}))

const realCreate = URL.createObjectURL
const realRevoke = URL.revokeObjectURL

function installFetch() {
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? '{}')) as { input: string }
    const index = requests.length + 1
    const signal = init?.signal ?? null
    const gen = generation

    if (live(gen)) {
      requests.push({ index, input: body.input, signal })
      mark('request-start', index)

      inFlight += 1
      maxInFlight = Math.max(maxInFlight, inFlight)
    }

    try {
      await new Promise<void>((resolve, reject) => {
        let done = false

        const timer = setTimeout(() => {
          done = true
          resolve()
        }, synthMs)

        // The abort contract separates "a barge frees the provider call" from
        // "a barge leaves it running to completion". A request only carries a
        // signal if synthesizeSpeechClientDirect() was handed one.
        signal?.addEventListener(
          'abort',
          () => {
            if (done) {
              return
            }

            done = true
            clearTimeout(timer)

            if (live(gen)) {
              aborted.push(index)
              mark('aborted', index)
            }

            reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))
          },
          { once: true }
        )
      })
    } finally {
      if (live(gen)) {
        inFlight -= 1
      }
    }

    if (!live(gen)) {
      return { arrayBuffer: async () => bytesFor(index), ok: true, status: 200, text: async () => '' }
    }

    if (failOnRequest === index) {
      throw new Error('openai TTS error (HTTP 500)')
    }

    completed.push(index)
    mark('request-done', index)

    return { arrayBuffer: async () => bytesFor(index), ok: true, status: 200, text: async () => '' }
  })
}

function reset() {
  generation += 1
  synthMs = 120
  playMs = 240
  failOnRequest = 0
  events = []
  requests = []
  completed = []
  aborted = []
  created = []
  revoked = []
  inFlight = 0
  maxInFlight = 0
  cursor = 0
  FakeAudio.instances = []
  clearVoiceClientConfigCache()
  $voicePlayback.set({ audioElement: null, messageId: null, sequence: 0, source: null, status: 'idle' })
}

const eventsOf = (kind: EventKind) => events.filter(event => event.kind === kind)
const playStarts = () => eventsOf('play-start').map(event => event.request)
const playedSentences = () => playStarts().map(index => requests[index - 1].input)

/** Requests already on the wire when the first audio began — 2 with lookahead. */
const requestsBeforeFirstPlay = () => {
  const firstPlay = events.find(event => event.kind === 'play-start')

  return firstPlay ? eventsOf('request-start').filter(event => event.at < firstPlay.at).length : 0
}

/** Per boundary: was chunk n+1 issued before chunk n finished playing? */
const lookaheadAtEachBoundary = () => {
  const started = eventsOf('request-start')
  const ended = eventsOf('ended')

  return started.slice(1).map((event, index) => (ended[index] ? event.at < ended[index].at : false))
}

async function waitFor(predicate: () => boolean, what: string, timeoutMs = 5_000) {
  const deadline = Date.now() + timeoutMs

  while (!predicate()) {
    if (Date.now() > deadline) {
      throw new Error(`timed out waiting for ${what}; events=${JSON.stringify(events)}`)
    }

    await sleep(5)
  }
}

async function openSession(messageId: string) {
  const session = await startSpeechStream({ messageId, source: 'read-aloud' })

  if (!session) {
    throw new Error('expected a client-direct speech session')
  }

  return session
}

describe('client-direct TTS at sentence boundaries (#150010)', () => {
  beforeEach(() => {
    reset()
    installFetch()
    vi.stubGlobal('Audio', FakeAudio)
    URL.createObjectURL = ((blob: Blob) => {
      const index = Math.round((blob.size - BYTES_BASE) / BYTES_STRIDE)
      const url = `${BLOB_PREFIX}${index}`

      created.push(url)

      return url
    }) as typeof URL.createObjectURL
    URL.revokeObjectURL = ((url: string) => {
      revoked.push(url)
    }) as typeof URL.revokeObjectURL
  })

  afterEach(() => {
    stopVoicePlayback()
    URL.createObjectURL = realCreate
    URL.revokeObjectURL = realRevoke
    vi.unstubAllGlobals()
  })

  it('issues one request per sentence — the new chunk only, never the accumulated reply', async () => {
    const session = await openSession('m-per-sentence')

    session.append(REPLY)
    session.finish()

    await expect(session.done).resolves.toBe('done')

    // The provider saw each sentence exactly once, in order. If a boundary ever
    // regressed to "synthesize everything accumulated so far", the tail requests
    // would carry two or three sentences and this list would not match.
    expect(requests.map(request => request.input)).toEqual(SENTENCES)

    // Belt and braces on the same claim: no request body contains any sentence
    // other than its own.
    for (const request of requests) {
      expect(SENTENCES.filter(sentence => request.input.includes(sentence))).toEqual([request.input])
    }

    // Nothing is re-sent: the request inputs reconstruct the reply exactly once.
    expect(requests.map(request => request.input).join(' ')).toBe(REPLY)

    // And what came out of the speaker is the same three sentences, in order.
    expect(playedSentences()).toEqual(SENTENCES)
    expect(maxInFlight).toBe(1)
    expect(created).toEqual(revoked)
  })

  it('puts sentence n+1 on the wire before sentence n finishes playing', async () => {
    const session = await openSession('m-lookahead')

    session.append(REPLY)
    session.finish()

    await expect(session.done).resolves.toBe('done')

    // Two provider calls are already in flight/issued by the time the first
    // sample is audible; without the lookahead the second cannot start until the
    // first chunk has finished playing.
    expect(requestsBeforeFirstPlay()).toBe(2)

    // Same claim measured at every boundary the reply actually had.
    expect(lookaheadAtEachBoundary()).toEqual([true, true])

    // The lookahead must not become parallelism: one slot keeps provider order
    // equal to playback order.
    expect(maxInFlight).toBe(1)
    expect(playStarts()).toEqual([1, 2, 3])
  })

  it('keeps the lookahead when a burst of boundaries arrives back-to-back', async () => {
    const session = await openSession('m-burst')

    // LLM deltas land in bursts: five sentences cut in the same tick, with no
    // await between appends.
    for (const sentence of BURST) {
      session.append(`${sentence} `)
    }

    session.finish()

    await expect(session.done).resolves.toBe('done')

    expect(requests.map(request => request.input)).toEqual(BURST)
    expect(requestsBeforeFirstPlay()).toBe(2)
    expect(lookaheadAtEachBoundary()).toEqual([true, true, true, true])
    expect(playedSentences()).toEqual(BURST)
    expect(maxInFlight).toBe(1)
    expect(created).toEqual(revoked)
  })

  it('holds a partial final sentence until the boundary, then speaks the tail last', async () => {
    synthMs = 400

    const session = await openSession('m-partial-tail')
    const head = 'A complete first sentence that is long enough to cut.'

    // The trailing fragment has no terminator: it must not be synthesized as-is.
    session.append(`${head} and the tail`)

    await waitFor(() => requests.length === 1, 'the first sentence to reach the provider')

    expect(requests.map(request => request.input)).toEqual([head])

    await waitFor(() => playStarts().length === 1, 'the head to become audible')

    // Still exactly one request: the unterminated tail is held, not synthesized.
    expect(requests).toHaveLength(1)

    session.finish()

    await expect(session.done).resolves.toBe('done')

    // On finish the tail is cut, synthesized and played after the head — it is
    // neither dropped nor appended to a re-synthesis of the head.
    expect(requests.map(request => request.input)).toEqual([head, 'and the tail'])
    expect(playedSentences()).toEqual([head, 'and the tail'])
    expect(created).toEqual(revoked)
  })

  it('aborts the prefetched request and revokes the blob when barged mid-playback', async () => {
    // Long audio, ordinary provider: the barge is guaranteed to land while chunk 2
    // is still on the wire because we wait for it to be issued rather than racing
    // a sleep. The wait is capped well inside chunk 1's playback, so on a tree
    // without the lookahead this arm fails fast with a readable event log.
    synthMs = 300
    playMs = 5_000

    const session = await openSession('m-barge-playback')

    session.append(REPLY)
    session.finish()

    await waitFor(() => requests.length === 2, 'the prefetched second request', 1_500)

    expect(playStarts()).toEqual([1])

    stopVoicePlayback()

    await expect(session.done).resolves.toBe('done')
    await sleep(50)

    expect(requests).toHaveLength(2)
    expect(completed).toEqual([1])
    expect(aborted).toEqual([2])
    // Exactly one blob was ever created, and the barge gave it back.
    expect(created).toEqual([`${BLOB_PREFIX}1`])
    expect(revoked).toEqual(created)
    expect(playStarts()).toEqual([1])
    expect($voicePlayback.get().status).toBe('idle')

    // Nothing queued behind the cut gets issued after the session settled.
    await sleep(300)
    expect(requests).toHaveLength(2)
  })

  it('aborts the first request and never touches the speaker when barged during synthesis', async () => {
    synthMs = 1_000

    const session = await openSession('m-barge-synthesis')

    session.append(REPLY)
    session.finish()

    await waitFor(() => requests.length === 1, 'the first request to reach the provider')

    stopVoicePlayback()

    // Nothing was audible yet, so the caller still owns the fallback decision.
    await expect(session.done).resolves.toBe('fallback')
    await sleep(50)

    expect(aborted).toEqual([1])
    expect(completed).toEqual([])
    expect(playStarts()).toEqual([])
    expect(created).toEqual([])
    expect(revoked).toEqual([])
  })

  it('revokes every blob and issues nothing further when barged mid-reply', async () => {
    synthMs = 200
    playMs = 400

    const session = await openSession('m-barge-mid-reply')

    session.append(REPLY)
    session.finish()

    // Barge while sentence 2 is audible: sentence 3 is the prefetched slot.
    await waitFor(() => playStarts().length === 2, 'the second sentence to start playing')

    const issuedAtBarge = requests.length

    stopVoicePlayback()

    await expect(session.done).resolves.toBe('done')
    await sleep(50)

    // Both blobs that were ever created have been given back — the playing one
    // included, which the playback await used to hold onto forever.
    expect(created).toEqual([`${BLOB_PREFIX}1`, `${BLOB_PREFIX}2`])
    expect(revoked).toEqual(created)
    expect(playStarts()).toEqual([1, 2])
    // The one request that was on the wire is freed, not left to complete.
    expect(aborted).toHaveLength(1)

    // The cut is final: nothing queued behind it is ever issued, and the
    // remaining sentence never reaches the speaker.
    await sleep(300)
    expect(requests).toHaveLength(issuedAtBarge)
    expect(playStarts()).toEqual([1, 2])
  })

  it('never cuts audible audio when a prefetched chunk fails', async () => {
    failOnRequest = 2

    const session = await openSession('m-prefetch-fails')

    session.append(REPLY)
    session.finish()

    await expect(session.done).resolves.toBe('done')

    // Sentence 1 played start-to-end; the failure belonged to the prefetched
    // sentence 2 and surfaced only after sentence 1 was done with it.
    expect(playStarts()).toEqual([1])
    expect(eventsOf('ended')).toHaveLength(1)
    expect(completed).toEqual([1])
    expect(requests).toHaveLength(2)
    expect(created).toEqual(revoked)
  })

  it('still speaks text that arrives while the last chunk is playing', async () => {
    playMs = 800
    synthMs = 100

    const session = await openSession('m-late-text')
    const [first, second] = SENTENCES

    // The trailing space is what a real delta stream carries: SENTENCE_CUT_RE
    // only cuts once whitespace follows the terminator.
    session.append(`${first} `)

    await waitFor(() => playStarts().length === 1, 'the first sentence to start playing')

    // A late delta lands mid-playback, with nothing queued behind it yet. It is
    // cut by ingest (not by the flush), which is the case the old pump could park
    // on: no request is in flight and playback is already underway.
    session.append(` ${second} `)
    session.finish()

    await expect(session.done).resolves.toBe('done')

    expect(playedSentences()).toEqual([first, second])
    expect(created).toEqual(revoked)
  })
})
