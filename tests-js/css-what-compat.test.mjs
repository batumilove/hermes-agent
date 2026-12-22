/** Exercise the installed selector consumers of the pinned css-what release. */
import { existsSync, readFileSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { load } from 'js-yaml'
import { expect, test } from 'vitest'

const root = new URL('../', import.meta.url)
const sidecar = new URL('plugins/platforms/photon/sidecar/', root)
const sidecarRequire = createRequire(new URL('package.json', sidecar))
// The root JS lane excludes this independent graph; install it to exercise the real consumers:
// npm --prefix plugins/platforms/photon/sidecar ci --ignore-scripts
const sidecarInstalled = existsSync(new URL('node_modules/cheerio/package.json', sidecar))

const html =
  '<ul class="list"><li><a href="https://a.example/x" title="one">one</a></li>' +
  '<li class="skip"><a href="/rel">two</a></li>' +
  '<li><a href="https://b.example" data-x="y">three</a></li></ul><p id="p">t</p>'
const selectors = [
  ['a[href]', 3],
  ['a[href^="https"]', 2],
  ["a[title='one']", 1],
  ['[data-x]', 1],
  ['li > a', 3],
  ['li:not(.skip) a', 2],
  ['li:nth-child(2n) a', 1],
  ['#p', 1],
  ['ul.list li:last-child a', 1],
]

test('active dependency graphs resolve only the patched css-what', () => {
  // Fumadocs replaces Docusaurus: neither docs nor the product workspace currently consumes
  // css-what. Check those active locks too so a returning consumer cannot bypass the floor.
  for (const path of ['pnpm-lock.yaml', 'apps/docs/package-lock.json', 'plugins/platforms/photon/sidecar/package-lock.json']) {
    const contents = readFileSync(new URL(path, root), 'utf8')
    const pnpm = path.endsWith('.yaml')
    const lock = pnpm ? load(contents) : JSON.parse(contents)
    const versions = Object.entries(lock.packages)
      .filter(([location]) => pnpm ? location.startsWith('css-what@') : location.endsWith('node_modules/css-what'))
      .map(([location, entry]) => pnpm ? location.slice('css-what@'.length) : entry.version)
    if (path.startsWith('plugins/')) expect(versions, path).toEqual(['8.1.0'])
    for (const version of versions) expect(version, path).toBe('8.1.0')
  }
})

test('Photon retains a verifiable registry resolution for the domutils engine', () => {
  const lock = JSON.parse(readFileSync(new URL('package-lock.json', sidecar), 'utf8'))
  expect(lock.packages['node_modules/domutils']).toMatchObject({ link: true, resolved: 'domutils-compat' })
  const engines = Object.entries(lock.packages)
    .filter(([location, entry]) => location.endsWith('node_modules/domutils') && !entry.link)
    .map(([, entry]) => entry)
  expect(engines).toHaveLength(1)
  const [engine] = engines
  expect(engine.version).toMatch(/^\d+\.\d+\.\d+$/)
  expect(engine.resolved).toBe(`https://registry.npmjs.org/domutils/-/domutils-${engine.version}.tgz`)
  expect(engine.integrity).toMatch(/^sha512-/)
})

test.skipIf(!sidecarInstalled)('the photon sidecar keeps attribute, structural and pseudo selectors', () => {
  const cheerioPath = realpathSync(sidecarRequire.resolve('cheerio'))
  expect(cheerioPath.startsWith(fileURLToPath(new URL('node_modules/', sidecar)))).toBe(true)
  const selectRequire = createRequire(sidecarRequire.resolve('css-select'))
  expect(selectRequire('css-what/package.json').version).toBe('8.1.0')
  const $ = sidecarRequire('cheerio').load(html)
  for (const [selector, count] of selectors) expect($(selector), selector).toHaveLength(count)
  expect($('a[title="one"]').attr('href')).toBe('https://a.example/x')
  const { selectAll } = sidecarRequire('css-select')
  const { parseDocument } = sidecarRequire('htmlparser2')
  const document = parseDocument(html)
  for (const [selector, count] of selectors) {
    expect(selectAll(selector, document.children), selector).toHaveLength(count)
  }
})

test.skipIf(!sidecarInstalled)('the photon sidecar reads page metadata with the patched engine', () => {
  const $ = sidecarRequire('cheerio').load(
    '<meta property="og:title" content="Title"><a href="/x" rel="nofollow">link</a><p>hello <b>world</b></p>'
  )
  expect($('meta[property="og:title"]').attr('content')).toBe('Title')
  expect($('a[rel="nofollow"]').text()).toBe('link')
  expect($('p b').text()).toBe('world')
})

test.skipIf(!sidecarInstalled)('Photon extracts Open Graph tags through the installed selector adapters', async () => {
  const scrape = sidecarRequire('open-graph-scraper')
  const { result } = await scrape({
    html: '<html><head><meta property="og:title" content="A &amp; B"><meta property="og:type" content="article"></head></html>'
  })
  expect(result.ogTitle).toBe('A & B')
  expect(result.ogType).toBe('article')
  const $ = sidecarRequire('cheerio').load(html)
  expect($('ul > li:even a').map((_, link) => $(link).text()).get()).toEqual(['one', 'three'])
})
