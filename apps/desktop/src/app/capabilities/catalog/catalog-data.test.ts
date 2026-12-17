import { afterEach, describe, expect, it, vi } from 'vitest'

import { fetchCatalog, parseCatalog } from './catalog-data'
import { type CatalogFacets, filterCatalog, sortCatalog } from './catalog-query'

afterEach(() => vi.unstubAllGlobals())

describe('public catalog data', () => {
  it('preserves every source and distinct install identifier, including same-named skills', () => {
    const rows = ['official', 'github', 'community', 'future-source'].map(source => ({
      name: 'research',
      identifier: `${source}/research`,
      source,
      author: `${source} maintainer`,
      description: `Research from ${source}`,
      category: 'research',
      categoryLabel: 'Research',
      tags: [`${source}-tag`],
      envVars: [`${source.toUpperCase()}_KEY`]
    }))

    // Same source, different identifier is also a distinct install target.
    rows.push({ ...rows[0], identifier: 'official/alternate/research' })

    const entries = parseCatalog('skills', rows)

    expect(entries).toHaveLength(rows.length)
    expect(new Set(entries.map(entry => entry.id)).size).toBe(rows.length)
    rows.forEach(row => {
      const entry = entries.find(candidate => candidate.identifier === row.identifier)
      expect(entry).toMatchObject({
        name: row.name,
        identifier: row.identifier,
        source: row.source,
        author: row.author,
        description: row.description,
        categoryLabel: row.categoryLabel,
        tags: row.tags,
        requirements: row.envVars
      })
      expect(entry?.search).toContain(row.source)
      expect(entry?.search).toContain(row.tags[0])
    })
  })

  it('keeps catalog identity separate from the source-qualified skill install target', () => {
    const [entry] = parseCatalog('skills', [
      {
        name: 'Apple Design',
        identifier: 'apple-design',
        source: 'ClawHub',
        installCmd: 'hermes skills install clawhub/apple-design'
      }
    ])

    expect(entry.identifier).toBe('apple-design')
    expect(entry.installIdentifier).toBe('clawhub/apple-design')
  })

  it('keeps each plugin tier, pinned install target, and published detail metadata together', () => {
    const rows = ['official', 'community', 'future-tier'].map(tier => ({
      name: `${tier}-plugin`,
      tier,
      repo: `https://github.com/example/${tier}-plugins`,
      subdir: 'packages/weather',
      sha: 'a'.repeat(40),
      maintainer: `${tier} maintainer`,
      overview: `Overview for ${tier}`,
      version: '1.2.3',
      requiresHermes: '>=0.17',
      platforms: ['macos', 'linux'],
      docsUrl: `https://example.com/${tier}/docs`,
      capabilities: {
        providesTools: [`${tier}_forecast`],
        providesHooks: ['on_session_start'],
        requiresEnv: ['WEATHER_KEY']
      }
    }))

    const entries = parseCatalog('plugins', rows)

    expect(entries).toHaveLength(rows.length)
    rows.forEach(row => {
      const entry = entries.find(candidate => candidate.name === row.name)
      expect(entry).toMatchObject({
        name: row.name,
        source: row.tier,
        repo: row.repo,
        sha: row.sha,
        subdir: row.subdir,
        author: row.maintainer,
        overview: row.overview,
        version: row.version,
        requiresHermes: row.requiresHermes,
        platforms: row.platforms,
        docsUrl: row.docsUrl,
        sourceUrl: row.repo,
        tools: row.capabilities.providesTools,
        hooks: row.capabilities.providesHooks,
        requirements: row.capabilities.requiresEnv
      })
      expect(entry?.search).toContain(row.capabilities.providesTools[0])
    })
  })

  it.each(['skills', 'plugins'] as const)('fetches only the published %s snapshot and parses it', async kind => {
    const rows = [
      {
        name: 'weather',
        identifier: 'official/weather',
        source: 'official',
        tier: 'official',
        repo: 'https://github.com/example/weather',
        sourceUrl: 'https://github.com/example/weather/blob/main/SKILL.md'
      }
    ]

    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => rows })
    vi.stubGlobal('fetch', fetch)

    expect(await fetchCatalog(kind)).toEqual(parseCatalog(kind, rows))
    expect(fetch).toHaveBeenCalledExactlyOnceWith(
      `https://nousresearch.github.io/hermes-agent/docs/api/${kind}.json`,
      expect.objectContaining({ credentials: 'omit', signal: expect.any(AbortSignal) })
    )
  })

  it('only renders plugin images hosted on GitHub so the browser never fans out to third-party hosts', () => {
    const base = { name: 'x', tier: 'community', repo: 'https://github.com/o/r', sha: 'a'.repeat(40), version: '1.4.0' }

    const [github, offhost, http] = parseCatalog('plugins', [
      { ...base, name: 'github', image: 'https://raw.githubusercontent.com/o/r/abc/banner.png' },
      { ...base, name: 'offhost', image: 'https://cdn.example.com/banner.png' },
      { ...base, name: 'http', image: 'http://github.com/o/r/banner.png' }
    ])

    expect(github.imageUrl).toBe('https://raw.githubusercontent.com/o/r/abc/banner.png')
    expect(github.version).toBe('1.4.0')
    expect(offhost.imageUrl).toBeNull()
    expect(http.imageUrl).toBeNull()
  })

  it('rejects a non-catalog response instead of treating an error payload as an empty catalog', () => {
    expect(() => parseCatalog('skills', { error: 'Service unavailable' })).toThrow('Invalid catalog response')
  })
})

describe('catalog card localization', () => {
  const base = {
    name: 'Ship a report',
    identifier: 'ship-a-report',
    source: 'official',
    description: 'Draft, review, and publish a report.',
    category: 'workflow',
    categoryLabel: 'Workflow'
  }

  it('falls back to English when the locale has no translation, silently', () => {
    const [entry] = parseCatalog('skills', [base], 'ru')

    expect(entry).toMatchObject({
      name: base.name,
      description: base.description,
      nameEn: base.name,
      descriptionEn: base.description,
      locale: 'en'
    })
  })

  it('shows the translation when the locale has one, and English only as the fallback pair', () => {
    const rows = [{ ...base, i18n: { ru: { name: 'Отчёт', description: 'Подготовьте и опубликуйте отчёт.' } } }]
    const [entry] = parseCatalog('skills', rows, 'ru')

    expect(entry).toMatchObject({ name: 'Отчёт', locale: 'ru', nameEn: base.name, descriptionEn: base.description })
    expect(entry.description).toBe('Подготовьте и опубликуйте отчёт.')
  })

  it('keeps English when the locale is not the row’s translation, even if another language has one', () => {
    const rows = [{ ...base, i18n: { ru: { name: 'Отчёт' } } }]

    expect(parseCatalog('skills', rows, 'en')[0].name).toBe(base.name)
  })

  it('reads suffixed fields (name_ru / description_ru) and normalizes pt-br vs pt_br', () => {
    const [entry] = parseCatalog('skills', [{ ...base, name_ru: 'Отчёт', description_ru: 'Подготовьте отчёт.' }], 'ru')
    expect(entry).toMatchObject({ name: 'Отчёт', locale: 'ru' })

    const [pt] = parseCatalog('skills', [{ ...base, name_pt_br: 'Relatório' }], 'pt-br')
    expect(pt.name).toBe('Relatório')
  })

  it('merges a partial translation field by field instead of blanking the rest', () => {
    const rows = [{ ...base, i18n: { ru: { name: 'Отчёт' } } }]

    expect(parseCatalog('skills', rows, 'ru')[0]).toMatchObject({ name: 'Отчёт', description: base.description })
  })

  it('lets a published overlay win over the manifest translation', () => {
    const rows = [{ ...base, i18n: { ru: { name: 'Отчёт (устаревшее)' } } }]
    const overlays = { 'ship-a-report': { name: 'Отчёт', description: base.description } }

    expect(parseCatalog('skills', rows, 'ru', overlays)[0].name).toBe('Отчёт')
  })

  it('falls back to English when a locale sidecar is missing, without failing the fetch', async () => {
    const fetch = vi.fn((url: string) =>
      Promise.resolve(
        url.endsWith('catalog-i18n.ru.json')
          ? { ok: false, status: 404, json: async () => ({}) }
          : { ok: true, json: async () => [base] }
      )
    )
    vi.stubGlobal('fetch', fetch)

    const [entry] = await fetchCatalog('skills', 'ru')

    expect(entry).toMatchObject({ name: base.name, locale: 'en' })
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining('catalog-i18n.ru.json'),
      expect.objectContaining({ credentials: 'omit' })
    )
  })

  it('searches by either name and ranks on both', () => {
    const rows = [{ ...base, i18n: { ru: { name: 'Отчёт', description: 'Подготовьте и опубликуйте отчёт.' } } }]
    const [entry] = parseCatalog('skills', rows, 'ru')
    const facets: CatalogFacets = { sources: [], categories: [], tags: [], installedOnly: false, updatesOnly: false }

    expect(entry.searchNames).toEqual(['отчёт', 'ship a report'])
    expect(filterCatalog([entry], facets, 'Отчёт', () => false, 'skills')).toHaveLength(1)
    expect(filterCatalog([entry], facets, 'report', () => false, 'skills')).toHaveLength(1)
    expect(filterCatalog([entry], facets, 'nope', () => false, 'skills')).toHaveLength(0)
  })

  it('sorts by the displayed name in the display locale, not the English one', () => {
    const rows = [
      { ...base, identifier: 'b-report', name: 'B report', i18n: { ru: { name: 'Б отчёт' } } },
      { ...base, identifier: 'a-report', name: 'A report', i18n: { ru: { name: 'А отчёт' } } }
    ]

    const ordered = sortCatalog(parseCatalog('skills', rows, 'ru'), 'name', 'skills', 'ru')

    expect(ordered.map(entry => entry.name)).toEqual(['А отчёт', 'Б отчёт'])
    expect(sortCatalog(parseCatalog('skills', rows, 'en'), 'name', 'skills').map(entry => entry.name)).toEqual([
      'A report',
      'B report'
    ])
  })
})
