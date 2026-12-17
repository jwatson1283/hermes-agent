import { skillCatalogInstallIdentifier } from '@hermes/shared'
import { queryOptions, useQuery } from '@tanstack/react-query'

import { CATALOG_ORIGIN } from '@/lib/plugin-catalog'
import { queryClient } from '@/lib/query-client'

import { curatedFeaturedRank, curationOwnsArtwork, officialCatalogArtwork } from './catalog-curation'

export type CatalogKind = 'skills' | 'plugins'

export interface CatalogEntry {
  id: string
  name: string
  description: string
  overview: string
  category: string
  categoryLabel: string
  source: string
  author: string
  identifier: string
  installIdentifier?: string | null
  repo: string
  sha: string
  subdir: string
  version: string
  requiresHermes: string
  tags: string[]
  platforms: string[]
  requirements: string[]
  tools: string[]
  hooks: string[]
  middleware?: string[]
  commands?: string[]
  license?: string
  sourceUrl: string | null
  docsUrl: string | null
  /** Catalog-provided media, restricted to the same GitHub hosts as the website. */
  imageUrl: string | null
  screenshots?: string[]
  addedAt?: string
  /** Installed skill the user locked against agent edits. */
  locked?: boolean
  /** Installed skill's use count (skills only). */
  usage?: number
  /** Installed entry with a newer upstream version. */
  updateAvailable?: boolean
  updatedAt?: string
  stars: number | null
  /** 1-based curated hero rank from the catalog feed (`catalog-curation.json`). */
  featured?: number
  search: string
  /** English canonical name: what the card shows when the current locale has no translation. */
  nameEn: string
  /** English canonical description, paired with `nameEn` for the disclosure and the search union. */
  descriptionEn: string
  /** Locale of the displayed name/description; 'en' when nothing was translated. */
  locale: string
  /** Name and identifier in search form (see `searchText`), for name-first ranking. */
  searchNames: string[]
  /** Tools, commands, category, author and tags in search form, the ranker's metadata tier. */
  searchMetadata: string
}

// The public domain redirects here without CORS headers on the redirect.
// Use the docs' actual static host, not GitHub's API or repository endpoints.
const CATALOG_BASE = 'https://nousresearch.github.io/hermes-agent/docs/api'
/** A download with no new bytes for this long is aborted (inactivity, not total time). */
const CATALOG_STALL_MS = 60_000
const text = (value: unknown): string => (typeof value === 'string' ? value : '')
const strings = (value: unknown): string[] => (Array.isArray(value) ? value.filter(v => typeof v === 'string') : [])

const IMAGE_HOSTS = new Set(['raw.githubusercontent.com', 'github.com'])

// URL.parse, not `new URL` in try/catch: most skill rows carry no repo or docs
// URL, and 200k thrown TypeErrors cost ~0.7s of main thread per catalog load.
const parseUrl = (value: unknown) => URL.parse(text(value))

/** Mirrors scripts/validate_plugin_catalog.py: https on a GitHub host, else no image. */
export function catalogImageUrl(value: unknown): string | null {
  const url = parseUrl(value)
  const host = url?.hostname.toLowerCase() ?? ''

  return url?.protocol === 'https:' && (IMAGE_HOSTS.has(host) || host.endsWith('.githubusercontent.com'))
    ? url.href
    : null
}

function webUrl(value: unknown): string | null {
  const url = parseUrl(value)

  return url?.protocol === 'https:' || url?.protocol === 'http:' ? url.href : null
}

/** Display form of a source or category id: domains stay verbatim (`browse.sh`),
 *  slugs read as words (`software-development` → `Software Development`). */
export const catalogLabel = (value: string) =>
  value.includes('.') ? value : value.replace(/[-_]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase())

/** The author line beside the source badge: empty when there is no author or it would only repeat the badge. */
export const catalogAuthor = ({ author, source }: Pick<CatalogEntry, 'author' | 'source'>) =>
  author.toLowerCase() === catalogLabel(source).toLowerCase() ? '' : author

const isoDate = (value: unknown) => (Number.isFinite(Date.parse(text(value))) ? text(value) : undefined)

/** Search form of text or a query: lowercase, `-`/`_` read as spaces, whitespace collapsed. */
export function searchText(value: string) {
  const lower = value.toLowerCase()

  // Most names are already plain words; skip the regex pass over a 100k-row feed when nothing changes.
  return /[-_\s]/.test(lower) ? lower.replace(/[-_\s]+/g, ' ').trim() : lower
}

/** Name and identifier in search form, once each (they are usually the same slug). */
function searchNames(name: string, identifier: string) {
  const byName = searchText(name)
  const byIdentifier = identifier === name ? byName : searchText(identifier)

  return byIdentifier === byName ? [byName] : [byName, byIdentifier]
}

/** A localized variant: the fields a non-English row overrides. */
export interface CatalogVariant {
  name?: string
  description?: string
}

/** Catalog rows can carry translations inline (`i18n: { ru: { name, description } }`) or as
 *  suffixed fields (`description_ru`). Suffixes use `_` instead of `-` so a subtag like `pt-br`
 *  round-trips as `pt_br`; lookups accept either separator. */
export function catalogVariants(row: any): Record<string, CatalogVariant> {
  const variants: Record<string, CatalogVariant> = {}

  const put = (locale: string, values: Record<string, unknown>) => {
    const name = text(values.name)
    const description = text(values.description)
    if (!name && !description) {
      return
    }

    const existing = variants[locale]
    variants[locale] = { name: name || existing?.name, description: description || existing?.description }
  }

  const i18n = row?.i18n
  if (i18n && typeof i18n === 'object' && !Array.isArray(i18n)) {
    for (const [locale, value] of Object.entries(i18n)) {
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        const fields = value as Record<string, unknown>
        put(locale, { name: fields.name, description: fields.description })
      }
    }
  }

  for (const [key, value] of Object.entries(row ?? {})) {
    const match = /^(name|description)_([a-z]{2,3}(?:_[a-z]{2,3})*)$/i.exec(key)
    if (match) {
      put(match[2], { [match[1]]: value })
    }
  }

  return variants
}

/** Lookup with both separators: rows and overlays may write `pt-br` or `pt_br`. */
function variantFor(variants: Record<string, CatalogVariant>, locale: string): CatalogVariant | undefined {
  return variants[locale] ?? variants[locale.replace('-', '_')] ?? variants[locale.replace('_', '-')]
}

const isLocaleTag = (value: unknown): value is string =>
  typeof value === 'string' && /^[a-z]{2}(?:[-_][a-z]{2,3})?$/.test(value.toLowerCase())

/** Normalize a UI/URL locale to a catalog tag; anything unrecognised falls back to English. */
export function catalogLocale(locale: unknown): string {
  return isLocaleTag(locale) ? locale.toLowerCase() : 'en'
}

/** Where an entry points: install id, source/docs links, artwork. */
function catalogLinks(kind: CatalogKind, row: any, rawName: string, source: string) {
  return {
    installIdentifier:
      kind === 'skills'
        ? skillCatalogInstallIdentifier({
            name: rawName,
            source,
            identifier: text(row.identifier),
            installIdentifier: text(row.installIdentifier)
          })
        : null,
    sourceUrl: webUrl(row.repo || row.sourceUrl),
    docsUrl:
      webUrl(row.docsUrl) || (text(row.docsPath) ? `${CATALOG_ORIGIN}/docs/user-guide/skills/${text(row.docsPath)}` : null),
    imageUrl: curationOwnsArtwork(kind, row) ? officialCatalogArtwork(kind, row) : catalogImageUrl(row.image),
    screenshots:
      kind === 'plugins'
        ? strings(row.screenshots)
            .map(catalogImageUrl)
            .filter((url): url is string => url !== null)
        : []
  }
}

/** Ranking signals: dates, stars, curated rank. */
function catalogSignals(kind: CatalogKind, row: any) {
  return {
    addedAt: isoDate(row.addedAt),
    updatedAt: isoDate(row.updatedAt),
    stars: typeof row.stars === 'number' && Number.isFinite(row.stars) ? row.stars : null,
    featured: typeof row.featured === 'number' && row.featured > 0 ? row.featured : curatedFeaturedRank(kind, row)
  }
}

function catalogEntry(
  kind: CatalogKind,
  row: any,
  locale: string,
  overlays: Record<string, CatalogVariant>
): CatalogEntry {
  const rawName = text(row.name)
  // Registry rows occasionally carry a stray front-matter delimiter ("---")
  // as their name; show the slug instead of a blank title.
  const name = /[\p{L}\p{N}]/u.test(rawName) ? rawName : text(row.identifier) || rawName
  const source = text(kind === 'plugins' ? row.tier : row.source)
  const identifier = text(row.identifier) || rawName
  const caps = row.capabilities ?? {}
  const category = text(row.category) || 'uncategorized'
  const categoryLabel = text(row.categoryLabel) || category
  const tags = strings(row.tags)
  const tools = strings(caps.providesTools)
  const hooks = strings(caps.providesHooks)
  const middleware = strings(caps.providesMiddleware)
  const commands = strings(row.commands)
  const platforms = strings(row.platforms)
  const requirements = strings(kind === 'plugins' ? caps.requiresEnv : row.envVars)
  const author = text(row.maintainer ?? row.author)
  const description = text(row.description)

  // Fallback chain, strongest first: an overlay file, the row's own `i18n`
  // map, then suffixed fields. Missing pieces fall back per field to English,
  // so one absent translation never blanks a card.
  const overlay = overlays[row.identifier] ?? overlays[`${source}:${identifier}`]
  const localized = overlay ?? variantFor(catalogVariants(row), locale)
  const localizedName = text(localized?.name) || name
  const localizedDescription = text(localized?.description) || description
  const hasLocalization = localizedName !== name || localizedDescription !== description

  return {
    id: `${source}:${identifier}`,
    name: localizedName,
    description: localizedDescription,
    nameEn: name,
    descriptionEn: description,
    locale: hasLocalization ? locale : 'en',
    overview: text(row.overview),
    category,
    categoryLabel,
    source,
    author,
    identifier,
    repo: text(row.repo),
    sha: text(row.sha),
    subdir: text(row.subdir),
    version: text(row.version),
    requiresHermes: text(row.requiresHermes),
    tags,
    tools,
    hooks,
    middleware,
    commands,
    license: text(row.license) || undefined,
    platforms,
    requirements,
    ...catalogLinks(kind, row, rawName, source),
    ...catalogSignals(kind, row),
    search: [
      localizedName,
      name,
      identifier,
      catalogLabel(name),
      localizedDescription,
      description,
      text(row.overview),
      author,
      category,
      categoryLabel,
      source,
      ...tags,
      ...tools,
      ...hooks,
      ...platforms,
      ...requirements,
      ...commands,
      ...middleware
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase(),
    // Normalized once here, off the typing path: per-keystroke normalization of a 100k-row feed
    // cost ~180 ms on a one-letter search. The display label (`catalogLabel`) normalizes to the
    // same text as the name, so name and identifier cover it. Both the localized and the English
    // name are indexed, so a query in either language finds the card.
    searchNames: [
      ...new Set(
        [...new Set([localizedName, name].filter(Boolean))].flatMap(form => searchNames(form, identifier))
      )
    ],
    searchMetadata: searchText([...tools, ...commands, category, categoryLabel, author, ...tags].filter(Boolean).join(' '))
  }
}

export function parseCatalog(
  kind: CatalogKind,
  data: unknown,
  locale = 'en',
  overlays: Record<string, CatalogVariant> = {}
): CatalogEntry[] {
  if (!Array.isArray(data)) {
    throw new Error('Invalid catalog response')
  }

  const target = catalogLocale(locale)
  const entries = new Map<string, CatalogEntry>()

  for (const row of data) {
    if (row && typeof row === 'object' && text(row.name)) {
      const entry = catalogEntry(kind, row, target, overlays)

      entries.set(entry.id, entry)
    }
  }

  return [...entries.values()]
}

/** Fetch the published snapshot; returns the raw rows so a locale overlay can be merged
 *  before parsing. */
async function fetchCatalogPayload(kind: CatalogKind): Promise<unknown> {
  // Bound inactivity, not total transfer time: a large skills snapshot can
  // take minutes on a healthy slow connection. Headers and each body chunk
  // get the same deadline; an actually stalled download still terminates.
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined

  const armDeadline = () => {
    clearTimeout(timer)
    timer = setTimeout(() => controller.abort(), CATALOG_STALL_MS)
  }

  armDeadline()

  try {
    // Same published snapshots as the docs galleries; no per-entry fan-out.
    const response = await fetch(`${CATALOG_BASE}/${kind}.json`, {
      credentials: 'omit',
      signal: controller.signal
    })

    if (!response.ok) {
      throw new Error(`Catalog HTTP ${response.status}`)
    }

    if (!response.body) {
      return await response.json()
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    const chunks: string[] = []
    armDeadline()

    try {
      while (true) {
        const { done, value } = await reader.read()

        if (done) {
          break
        }

        if (value.byteLength > 0) {
          armDeadline()
        }

        chunks.push(decoder.decode(value, { stream: true }))
      }
    } finally {
      reader.releaseLock()
    }

    clearTimeout(timer)
    chunks.push(decoder.decode())

    return JSON.parse(chunks.join(''))
  } catch (error) {
    // Chromium can turn our abort into "The user aborted a request." The
    // controller, not that browser-dependent exception name, owns the cause.
    if (controller.signal.aborted) {
      throw new Error(`Catalog download timed out after ${CATALOG_STALL_MS / 1000} seconds without progress. Please try again.`)
    }

    throw error
  } finally {
    clearTimeout(timer)
  }
}

/** A localized feed is the English snapshot plus a sidecar overlay, so a missing
 *  sidecar degrades to per-field English instead of an empty catalog. */
export async function fetchCatalog(kind: CatalogKind, locale = 'en'): Promise<CatalogEntry[]> {
  const target = catalogLocale(locale)
  const rows = await fetchCatalogPayload(kind)

  if (target === 'en') {
    return parseCatalog(kind, rows, 'en')
  }

  const overlays = await fetchCatalogOverlays(kind, target)

  return parseCatalog(kind, rows, target, overlays ?? {})
}

/** `${CATALOG_BASE}/catalog-i18n.<locale>.json`, keyed by package id. An absent or
 *  malformed sidecar is a normal fallback, not an error: a page must not blank out
 *  because one translation file failed. */
async function fetchCatalogOverlays(kind: CatalogKind, locale: string): Promise<Record<string, CatalogVariant> | null> {
  try {
    const response = await fetch(`${CATALOG_BASE}/catalog-i18n.${locale}.json`, { credentials: 'omit' })

    if (!response.ok) {
      return null
    }

    return parseCatalogOverlays(await response.json())
  } catch {
    return null
  }
}

/** Accepts the documented shape (`{ "overlays": { id: { name, description } } }`), a row list,
 *  or a bare id → variant map; anything else yields null. Overlay wins over the manifest:
 *  a published correction to a translated name/description must beat a stale one in the
 *  skill's own front matter. */
function parseCatalogOverlays(data: unknown): Record<string, CatalogVariant> | null {
  if (!data || typeof data !== 'object') {
    return null
  }

  const raw =
    (data as { overlays?: unknown }).overlays ??
    (data as { entries?: unknown }).entries ??
    data

  if (!raw || typeof raw !== 'object') {
    return null
  }

  const overlays: Record<string, CatalogVariant> = {}

  if (Array.isArray(raw)) {
    for (const row of raw) {
      if (row && typeof row === 'object' && text(row.identifier)) {
        const fields = row as Record<string, unknown>
        overlays[text(fields.identifier)] = {
          name: text(fields.name) || undefined,
          description: text(fields.description) || undefined
        }
      }
    }
  } else {
    for (const [id, value] of Object.entries(raw)) {
      if (value && typeof value === 'object') {
        const fields = value as Record<string, unknown>
        overlays[id] = { name: text(fields.name) || undefined, description: text(fields.description) || undefined }
      }
    }
  }

  return Object.keys(overlays).length ? overlays : null
}

/** The query key for a catalog feed, locale included: a locale switch must refetch
 *  with that locale's overlay rather than reuse the English snapshot. */
export const catalogQueryKey = (kind: CatalogKind, locale = 'en') => ['public-catalog', kind, catalogLocale(locale)]

const catalogQuery = (kind: CatalogKind, locale = 'en') =>
  queryOptions({
    queryKey: catalogQueryKey(kind, locale),
    queryFn: () => fetchCatalog(kind, locale),
    staleTime: 30 * 60_000,
    // The skills snapshot parses to ~100k rows; release it once the page has
    // been left long enough that a revisit is a fresh browse anyway.
    gcTime: 30 * 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchOnMount: false,
    retryOnMount: false,
    retry: false
  })

export function useCatalog(kind: CatalogKind, wanted = true, locale = 'en') {
  return useQuery({
    ...catalogQuery(kind, locale),
    // A failed catalog stays parked across remounts (tab switches) until the
    // user explicitly chooses Try again. A page that lists only what is installed never asks.
    enabled: query => wanted && query.state.status !== 'error'
  })
}

/** Warm a catalog while the browser is idle so switching tabs doesn't pay the fetch + parse. */
export function prefetchCatalogWhenIdle(kind: CatalogKind, locale = 'en') {
  const prefetch = () => void queryClient.prefetchQuery(catalogQuery(kind, locale))

  if (typeof window.requestIdleCallback === 'function') {
    let cancelled = false

    const id = window.requestIdleCallback(() => {
      if (!cancelled) {
        prefetch()
      }
    }, { timeout: 5_000 })

    return () => {
      cancelled = true

      if (typeof window.cancelIdleCallback === 'function') {
        window.cancelIdleCallback(id)
      }
    }
  }

  const id = window.setTimeout(prefetch, 0)

  return () => {
    window.clearTimeout(id)
  }
}
