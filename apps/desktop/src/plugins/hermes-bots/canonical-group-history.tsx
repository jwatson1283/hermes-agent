import * as sdk from '@hermes/plugin-sdk'
import { Codicon, Tip, type ToolRecord } from '@hermes/plugin-sdk'
import { memo, type ReactNode, useEffect, useMemo, useRef, useState } from 'react'

import { type CanonicalGroupAttachment, CanonicalGroupAttachments, fetchCanonicalGroupAttachment } from './canonical-group-attachments'
import { type CanonicalGroupLabels, useCanonicalGroupLabels } from './canonical-group-labels'
import { ASSIGNMENT_EVENT_KIND, CanonicalGroupAssignmentRow } from './canonical-group-lead'
import { CanonicalGroupContinuedRow, CanonicalGroupPausedRow, type CanonicalGroupPausedRowProps, CanonicalGroupRoutedRow, CONTINUED_EVENT_KIND, isBoundedActivity, pausedDiscussions, ROUTED_EVENT_KIND } from './canonical-group-routed'
import type { CanonicalGroupBinding, CanonicalRoomMember } from './canonical-groups'
import { groupMentionText } from './group-mention-text'
import type { GroupReasonMessages } from './group-reason-locales'
import { groupReasonText } from './group-reason-text'
import { type RoomHandoff, roomHandoffs, type RoomLogEvent } from './group-room-status'
import { fill, ROOM_AVATAR_SIZE, RoomActivityRow, RoomMessage, RoomNoticeRow } from './group-room-ui'
import { botsText } from './i18n'

const MessageTextContent = typeof sdk === 'undefined' ? undefined : sdk.MessageTextContent
// Feature-detected like the renderer above: an embedding without the shared tool rows keeps today's history.
const ToolRecordRows = typeof sdk === 'undefined' || !('ToolRecordRows' in sdk) ? undefined : sdk.ToolRecordRows

/** The gateway's display-only record of a settled reply's tool calls (``turn.tools``). */
export const TOOLS_EVENT_KIND = 'turn.tools'

/** A reply's finished tool calls, and how many past the gateway's cap were left out. */
interface RecordedTools {
  records: ToolRecord[]
  omitted?: number
}

/** A tools event's value, cached per event object so rebuilding the map for a longer log keeps the object identity. */
const toolRecordCache = new WeakMap<CanonicalGroupEvent, RecordedTools | undefined>()

/** ``message_event_id`` -> that reply's finished tool calls; an older gateway sends none. */
function toolRecordsByMessage(events: readonly CanonicalGroupEvent[]): Map<string, RecordedTools> {
  const byMessage = new Map<string, RecordedTools>()

  for (const event of events) {
    const cached = toolRecordCache.get(event)

    if (cached !== undefined) {
      if (event.kind === TOOLS_EVENT_KIND) {byMessage.set(event.payload.message_event_id as string, cached)}
      continue
    }

    const { message_event_id: messageId, omitted, tools } = event.payload

    if (event.kind === TOOLS_EVENT_KIND && typeof messageId === 'string' && Array.isArray(tools)) {
      const value: RecordedTools = {
        records: tools.filter((tool): tool is ToolRecord => typeof tool?.name === 'string'),
        ...(typeof omitted === 'number' && omitted > 0 ? { omitted } : {})
      }
      toolRecordCache.set(event, value)
      byMessage.set(messageId, value)
    }
  }

  return byMessage
}

export interface CanonicalGroupEvent {
  seq: number
  event_id?: string
  room_id?: string
  kind: string
  payload: { text?: string; content?: string; attachments?: CanonicalGroupAttachment[]; member_id?: string; error?: string; reason?: string; reason_code?: string; status?: string; [key: string]: unknown }
  actor?: { kind?: string; id?: string; display_name?: string }
  created_at?: number
}

interface CanonicalGroupHistoryProps {
  binding: CanonicalGroupBinding
  events: CanonicalGroupEvent[]
  members?: CanonicalRoomMember[]
  disabled?: boolean
  /** Whether the room gateway offers file downloads and inline previews. */
  downloads?: boolean
  /** Hover Reply on a member's message: address the composer to that member. */
  onReply?: (member: CanonicalRoomMember | undefined, text: string, thread: string | undefined, author: string) => void
  /** A member's face; the workspace passes the Bot Mode avatar. */
  avatarFor?: (name: string, size: number, member?: CanonicalRoomMember) => ReactNode
  /** Bumped when the workspace replaces the whole log (new authority epoch), so cached rows are dropped. */
  revision?: number
  /** Continue/Stop for a paused discussion; absent `maxContinues` (older runtime) keeps the plain limit notice. */
  pause?: Pick<CanonicalGroupPausedRowProps, 'busy' | 'stopping' | 'onContinue' | 'onStop'> & { maxContinues?: number }
}

/** The server stamps every `groups.send` from this Desktop as this principal, so it has no name of its own. */
const isOwnDesktopMessage = (event: CanonicalGroupEvent) =>
  event.kind === 'message.user' && event.actor?.kind === 'user' && event.actor.id === 'desktop' && !event.actor.display_name

function eventAuthor(event: CanonicalGroupEvent, roster: Map<string, CanonicalRoomMember>, isMessage: boolean, you: string) {
  if (isOwnDesktopMessage(event)) {return you}

  const memberId = isMessage
    ? event.actor?.kind === 'member' ? event.actor.id : undefined
    : event.payload.member_id

  const member = roster.get(memberId ?? '')

  // The log's label preserves who spoke even if the roster has since changed.
  return (isMessage ? event.actor?.display_name : undefined) || member?.display_name || member?.handle ||
    (isMessage ? event.actor?.id : memberId)
}

// The gateway stamps scheduler posts with a `cron:` / `cron-notice:` actor; a client cannot mint one.
const isScheduledPost = (event: CanonicalGroupEvent) => event.kind === 'message.user' && /^cron(-notice)?:/.test(event.actor?.id ?? '')

function eventTimeMs(timestamp?: number) {
  if (typeof timestamp !== 'number') {return undefined}
  const at = timestamp * 1000

  return Number.isFinite(new Date(at).getTime()) ? at : undefined
}

function EventBody({ decorateText, event, labels, notice }: {
  decorateText?: (children: ReactNode) => ReactNode; event: CanonicalGroupEvent; labels: GroupReasonMessages & { turnNoAnswer: string }; notice?: string
}) {
  if (notice) {
    const reason = event.payload.error || event.payload.reason || event.payload.reason_code
    const detail = reason === 'member_unavailable' ? labels.turnNoAnswer : groupReasonText(event.payload.error, labels) ||
      groupReasonText(event.payload.reason, labels) || groupReasonText(event.payload.reason_code, labels)

    return <p className="min-w-0 text-[length:calc(0.6875rem*var(--conversation-meta-scale,1))] text-(--ui-text-tertiary)" data-selectable-text="true">
      <strong className="font-medium text-(--ui-text-secondary)">{notice}</strong>{detail && <>: {detail}</>}
    </p>
  }

  const text = event.payload.text || event.payload.content || ''

  // Remote room text cannot resolve local files, images, directives or rich fences.
  // The shared preview renderer permits only explicit public web links, opened on a click.
  return MessageTextContent ? <MessageTextContent decorateText={decorateText} media={false} previewOnly text={text} /> : <>{text}</>
}

// Previews download the whole file over RPC; larger or unsized images keep only Download.
const IMAGE_PREVIEW_MAX_BYTES = 5 * 1024 * 1024

// Automatic previews share a small download budget per connection, in request order; a file already
// downloading is joined rather than requested again. Manual Download stays outside it. The budget is
// per connection because a remote whose dial hangs holds its slots for good, and must not stall others.
type Preview = Awaited<ReturnType<typeof fetchCanonicalGroupAttachment>>
interface PreviewQueue { slots: number; waiters: Array<() => void> }
const previewDownloads = new Map<string, Promise<Preview>>()
const previewQueues = new Map<string, PreviewQueue>()

function releasePreviewSlot(queue: PreviewQueue) {
  const next = queue.waiters.shift()

  if (next) {next()} else {queue.slots++}
}

function queuePreview(connectionId: string, key: string, fetch: () => Promise<Preview>, onPreview: (preview: Preview) => void) {
  const queue = previewQueues.get(connectionId) ?? { slots: 2, waiters: [] }
  previewQueues.set(connectionId, queue)
  let cancelled = false
  const deliver = (download: Promise<Preview>) => void download.then(preview => { if (!cancelled) {onPreview(preview)} }, () => undefined)

  const run = () => {
    let download = previewDownloads.get(key)

    if (download) {releasePreviewSlot(queue)} else {
      download = fetch().finally(() => { previewDownloads.delete(key); releasePreviewSlot(queue) })
      previewDownloads.set(key, download)
    }

    deliver(download)
  }

  const running = previewDownloads.get(key)

  if (running) {deliver(running)} else if (queue.slots > 0) {queue.slots--; run()} else {queue.waiters.push(run)}

  // A preview that leaves before its turn gives up its place without sending a request.
  return () => {
    cancelled = true
    const at = queue.waiters.indexOf(run)

    if (at >= 0) {queue.waiters.splice(at, 1)}
  }
}

function ImagePreview({ binding, eventId, attachment, disabled }: {
  binding: CanonicalGroupBinding; eventId: string; attachment: CanonicalGroupAttachment; disabled: boolean
}) {
  const [src, setSrc] = useState('')
  const [near, setNear] = useState(false)
  const box = useRef<HTMLDivElement>(null)
  const { attachment_id: attachmentId, size } = attachment
  const { connectionId, profile, roomId } = binding
  const previewable = !!attachmentId && size !== undefined && size <= IMAGE_PREVIEW_MAX_BYTES

  // History loads the whole room: fetch only near the viewport. Leaving before its turn gives up the queued place;
  // a started download runs to completion and is shared if the preview returns.
  useEffect(() => {
    const el = box.current

    if (src || disabled || !el) {return}
    const observer = new IntersectionObserver(entries => setNear(entries[entries.length - 1].isIntersecting), { rootMargin: '200px' })
    observer.observe(el)

    return () => observer.disconnect()
  }, [src, disabled])

  useEffect(() => {
    if (disabled || !near || !attachmentId || !previewable) {return}
    let url = ''
    const key = JSON.stringify([connectionId, profile, roomId, eventId, attachmentId])

    // A failed preview leaves the Download button as the way to the file.
    const cancel = queuePreview(connectionId, key, () => fetchCanonicalGroupAttachment({ connectionId, profile, roomId }, eventId, attachmentId), ({ bytes, mime }) => {
      url = URL.createObjectURL(new Blob([bytes], { type: mime }))
      setSrc(url)
    })

    // Dropping `near` makes a re-shown room wait on the observer again, not refetch every preview seen so far at once.
    return () => { cancel(); URL.revokeObjectURL(url); setSrc(''); setNear(false) }
  }, [connectionId, profile, roomId, eventId, attachmentId, disabled, near, previewable])

  return previewable ? <div ref={box}>{src && <img alt={attachment.name} className="max-h-64 max-w-full rounded object-contain" src={src} />}</div> : null
}

/**
 * Fingerprint of the string labels a row prints. Rows are cached per seq, so this must change when
 * any shown string changes (a language switch does); function-valued labels are excluded because no
 * row renders them and the i18n store rebuilds them together with the strings they read.
 */
function labelsFingerprint(labels: CanonicalGroupLabels): string {
  let out = ''

  for (const key in labels) {
    const value: unknown = (labels as unknown as Record<string, unknown>)[key]
    if (typeof value === 'string') {out += `${key}=${value};`}
  }

  return out
}

export function CanonicalGroupHistory({ avatarFor, binding, events, members = [], disabled = false, downloads = true, onReply, pause, revision = 0 }: CanonicalGroupHistoryProps) {
  const labels = useCanonicalGroupLabels()
  const b = botsText()
  // The roster is the current members plus everyone a `room.members_changed` event removed. The log is
  // append-only with a monotonic seq, so the last such seq fully determines it; keying the memo on that
  // seq (instead of the whole log) keeps the map's identity stable when a message is appended, which is
  // what lets every row that received no new props bail out of re-rendering.
  const lastMembershipSeq = useMemo(() => {
    let seq = 0

    for (const event of events) {
      if (event.kind === 'room.members_changed') { seq = event.seq }
    }

    return seq
  }, [events])
  const roster = useMemo(() => {
    const historical = events.flatMap(event => event.kind === 'room.members_changed' && Array.isArray(event.payload.previous_members)
      ? event.payload.previous_members as CanonicalRoomMember[] : [])

    return new Map([...historical, ...members].map(member => [member.member_id, member]))
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `lastMembershipSeq` and `revision` determine the roster content (append-only log, or a replaced epoch)
  }, [lastMembershipSeq, revision, members])
  const attributedMembers = useMemo(() => [...roster.values()], [roster])
  const mentionText = useMemo(() => {
    if (!members.length) {return undefined}

    return groupMentionText(
      members.map(member => ({ name: member.handle || member.profile || member.member_id })),
      { mentionBot: b.group.mentionBot, mentionEveryone: b.group.mentionEveryone, mentionUser: labels.you }
    )
  }, [b.group.mentionBot, b.group.mentionEveryone, labels.you, members])
  const maxContinues = pause?.maxContinues
  const pauses = useMemo(() => typeof maxContinues === 'number' ? pausedDiscussions(events, maxContinues) : undefined, [events, maxContinues])
  const toolRecords = useMemo(() => ToolRecordRows ? toolRecordsByMessage(events) : undefined, [events])

  // One members × events scan per log or roster change, not per render.
  const handoffsAfter = useMemo(() => {
    const byEvent = new Map<number, RoomHandoff[]>()

    for (const handoff of roomHandoffs(events as RoomLogEvent[], members)) {
      const after = byEvent.get(handoff.afterSeq)

      if (after) {after.push(handoff)} else {byEvent.set(handoff.afterSeq, [handoff])}
    }

    return byEvent
  }, [events, members])

  const nameOf = (id: string) => { const member = roster.get(id);

 return member?.display_name || member?.handle || id }

  // Built from string labels so the map keeps its identity when a message is appended (the row memo
  // compares it by reference).
  const notices = useMemo(() => new Map([
    ['turn.failed', labels.turnFailed],
    ['turn.cancelled', labels.turnCancelled],
    ['turn.deferred', labels.turnDeferred],
    ['member.unavailable', labels.memberUnavailable],
    ['room.stop_requested', labels.roomStopped],
    ['room.disbanded', labels.roomDisbanded],
    ['authority.lost', labels.authorityLost]
  ]), [labels.turnFailed, labels.turnCancelled, labels.turnDeferred, labels.memberUnavailable, labels.roomStopped, labels.roomDisbanded, labels.authorityLost])

  // Rows close over the roster, the translated labels, the notices and the roster-derived names, so an
  // element is only reused while those stay the same (a language change or a new membership drops the
  // cache). The log is append-only, so an element for an earlier seq is never rebuilt when a new message
  // lands: building 2900 elements per append was the O(rows) part of the cost, and reusing them makes
  // an append O(new rows). Handoff lines and paused rows are left out of the cache on purpose — a member
  // message that mentions someone adds a line after an *earlier* row, and paused rows close over the
  // live pause handlers, whose identity changes on every render (the composer typing is one); those are
  // rare, and rebuilding them keeps the click on the current handler.
  interface RowCache { key: string; deps: unknown[]; nodes: Map<number, { eventId: string | undefined; node: ReactNode }> }
  const rowCache = useRef<RowCache | null>(null)
  const labelsKey = labelsFingerprint(labels)
  const bindingKey = `${binding.connectionId}|${binding.profile}|${binding.roomId}`
  const deps = [revision, disabled, downloads, labelsKey, roster, mentionText, notices, attributedMembers, onReply, bindingKey]
  const rowKey = `${revision}|${bindingKey}|${disabled ? 1 : 0}${downloads ? 1 : 0}:${labelsKey}`
  const cache = rowCache.current

  if (!cache || cache.key !== rowKey || cache.deps.length !== deps.length || !cache.deps.every((d, i) => Object.is(d, deps[i]))) {
    rowCache.current = { key: rowKey, deps, nodes: new Map() }
  }

  const store = rowCache.current!.nodes

  /** One log entry as its row element, keyed by seq; handoff lines and paused rows are siblings rendered fresh. */
  const renderRow = (event: CanonicalGroupEvent): ReactNode =>
    event.kind === ASSIGNMENT_EVENT_KIND ? <CanonicalGroupAssignmentRow event={event} key={event.seq} members={attributedMembers} />
      : event.kind === ROUTED_EVENT_KIND ? <CanonicalGroupRoutedRow event={event} key={event.seq} members={attributedMembers} />
        : event.kind === CONTINUED_EVENT_KIND ? <CanonicalGroupContinuedRow key={event.seq} />
          : pause && pauses && isBoundedActivity(event)
            ? <CanonicalGroupPausedRow busy={pause.busy} event={event} key={event.seq} onContinue={pause.onContinue} onStop={pause.onStop} paused={pauses.get(event.seq) ?? { count: 0, actionable: false }} stopping={pause.stopping} />
              : <HistoryRow avatarFor={avatarFor} binding={binding} decorateText={mentionText} disabled={disabled || !downloads} event={event} key={event.seq} labels={labels} notices={notices} onReply={onReply} roster={roster} tools={event.event_id ? toolRecords?.get(event.event_id) : undefined} />

  const nodes: ReactNode[] = []
  for (const event of events) {
    // A paused row is rebuilt every render: its handlers are the live ones, and there are only a few of them.
    const paused = !!pause && !!pauses && isBoundedActivity(event)
    const hit = paused ? undefined : store.get(event.seq)
    // seq is monotonic, but the event id is the identity: a stale entry for the same seq would render the
    // wrong message.
    const usable = hit && hit.eventId === event.event_id ? hit : undefined
    let row = usable?.node

    if (!row) {
      row = renderRow(event)

      if (!paused) {store.set(event.seq, { eventId: event.event_id, node: row })}
    }

    nodes.push(row)
    for (const handoff of handoffsAfter.get(event.seq) ?? []) {
      nodes.push(<RoomActivityRow key={`handoff:${event.seq}:${handoff.to}`}>{fill(labels.handoff, { from: nameOf(handoff.from), to: nameOf(handoff.to) })}</RoomActivityRow>)
    }
  }

  return <>{nodes}</>
}

interface HistoryRowProps extends Pick<CanonicalGroupHistoryProps, 'avatarFor' | 'binding' | 'onReply'> {
  decorateText?: (children: ReactNode) => ReactNode
  disabled: boolean
  event: CanonicalGroupEvent
  labels: CanonicalGroupLabels
  notices: Map<string, string>
  roster: Map<string, CanonicalRoomMember>
  /** The reply's finished tool calls (``turn.tools``). */
  tools?: RecordedTools
}

function HistoryRowImpl({ avatarFor, binding, decorateText, disabled, event, labels, notices, onReply, roster, tools }: HistoryRowProps) {

  if (event.kind === 'room.members_changed') {
    const { previous_members: previous, members: next } = event.payload

    if (!Array.isArray(previous) || !Array.isArray(next)) {return null}
    const before = new Map((previous as CanonicalRoomMember[]).map(member => [member.member_id, member]))
    const after = new Map((next as CanonicalRoomMember[]).map(member => [member.member_id, member]))
    const removed = [...before.values()].filter(member => !after.has(member.member_id))
    const added = [...after.values()].filter(member => !before.has(member.member_id))

    return <>
      {removed.map(member => <RoomActivityRow icon="sign-out" key={member.member_id}>
        {fill(labels.memberRemoved, { name: member.display_name || member.handle || member.member_id })}
      </RoomActivityRow>)}
      {added.map(member => <RoomActivityRow icon="person-add" key={member.member_id}>
        {fill(labels.memberAdded, { name: member.display_name || member.handle || member.member_id })}
      </RoomActivityRow>)}
    </>
  }

  const notice = event.kind === 'room.activity' && event.payload.status === 'bounded' ? labels.workLimitReached : notices.get(event.kind)
  const isMessage = MESSAGE_KINDS.has(event.kind)

  if (!notice && !isMessage) {return null}
  const author = eventAuthor(event, roster, isMessage, labels.you)
  const memberId = isMessage ? (event.actor?.kind === 'member' ? event.actor.id : undefined) : event.payload.member_id
  const member = roster.get(memberId ?? '')

  if (notice) {
    return <RoomNoticeRow avatar={member && avatarFor?.(member.profile || member.handle, 16, member)} kind={event.kind}>
      {author && <span className="shrink-0 font-medium text-(--ui-text-secondary)">{author}</span>}
      <EventBody event={event} labels={labels} notice={notice} />
    </RoomNoticeRow>
  }

  return <MessageRow author={author} avatarFor={avatarFor} binding={binding} decorateText={decorateText} disabled={disabled} event={event} labels={labels} member={member} memberId={memberId} onReply={onReply} tools={tools} />
}

const HistoryRow = memo(HistoryRowImpl)

const MESSAGE_KINDS = new Set(['message', 'message.user', 'message.member'])

function MessageRow({ author, avatarFor, binding, decorateText, disabled, event, labels, member, memberId, onReply, tools }: Omit<HistoryRowProps, 'notices' | 'roster'> & {
  author?: string; member?: CanonicalRoomMember; memberId?: string
}) {
  const isUser = event.actor?.kind !== 'member'
  const text = event.payload.text || event.payload.content || ''
  const canReply = !!onReply && !!text && (!!member || typeof event.payload.thread_id === 'string')
  const face = isUser ? undefined : avatarFor?.(member?.profile || member?.handle || memberId || author || 'bot', ROOM_AVATAR_SIZE, member)

  const badge = isScheduledPost(event)
    ? <span className="shrink-0 rounded bg-(--ui-surface-2) px-1 text-[length:calc(0.625rem*var(--conversation-meta-scale,1))] text-(--ui-text-secondary)">{labels.scheduledPost}</span>
    : undefined

  return <RoomMessage actions={canReply ? <ReplyAction author={author ?? ''} event={event} labels={labels} member={isUser ? undefined : member} onReply={onReply!} text={text} /> : undefined}
    author={author} avatar={face} badge={badge} handle={isUser ? undefined : member?.handle} isUser={isUser} timestampMs={eventTimeMs(event.created_at)}>
    {!isUser && !!tools?.records.length && ToolRecordRows && <ToolRecordRows id={`${binding.roomId}:${event.event_id}`} omitted={tools.omitted} records={tools.records} />}
    <EventBody decorateText={decorateText} event={event} labels={labels} />
    <EventFiles binding={binding} disabled={disabled} event={event} />
  </RoomMessage>
}

function EventFiles({ binding, disabled, event }: { binding: CanonicalGroupBinding; disabled: boolean; event: CanonicalGroupEvent }) {
  const previewEventId = event.room_id === binding.roomId ? event.event_id : undefined

  return <>
    {previewEventId && event.payload.attachments?.filter(a => a.kind === 'image').map(a =>
      <ImagePreview attachment={a} binding={binding} disabled={disabled} eventId={previewEventId} key={a.attachment_id ?? a.name} />)}
    {!!event.payload.attachments?.length && <CanonicalGroupAttachments
      attachments={event.payload.attachments.map(attachment => ({ ...attachment, event_id: event.event_id }))}
      binding={binding} disabled={disabled || !event.event_id || event.room_id !== binding.roomId} readOnly />}
  </>
}

/** Hover Reply: continue this message's thread, addressed to its author. */
function ReplyAction({ author, event, labels, member, onReply, text }: {
  author: string; event: CanonicalGroupEvent; labels: CanonicalGroupLabels; member?: CanonicalRoomMember; text: string
  onReply: NonNullable<CanonicalGroupHistoryProps['onReply']>
}) {
  const label = fill(labels.replyTo, { name: author })
  const thread = typeof event.payload.thread_id === 'string' ? event.payload.thread_id : undefined

  return <Tip label={label}>
    <sdk.Button aria-label={label} className="text-(--ui-text-tertiary)" onClick={() => onReply(member, text, thread, author)} size="icon-xs" variant="ghost">
      <Codicon name="reply" />
    </sdk.Button>
  </Tip>
}
