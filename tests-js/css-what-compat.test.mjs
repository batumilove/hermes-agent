/** Exercise the installed selector consumers of the pinned css-what release. */
import { existsSync, readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { expect, test } from 'vitest'

const root = new URL('../', import.meta.url)
const websiteRequire = createRequire(new URL('website/package.json', root))
const sidecarRequire = createRequire(new URL('plugins/platforms/photon/sidecar/package.json', root))
// The JS lanes install the root and website graphs only; the sidecar is exercised when its
// graph is present: npm --prefix plugins/platforms/photon/sidecar ci --ignore-scripts
const sidecarInstalled = existsSync(new URL('plugins/platforms/photon/sidecar/node_modules/cheerio/package.json', root))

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

function lockedVersions(scope, name) {
  const lock = JSON.parse(readFileSync(new URL(`${scope}package-lock.json`, root), 'utf8'))
  return Object.entries(lock.packages)
    .filter(([path]) => path.endsWith(`node_modules/${name}`))
    .map(([, entry]) => entry.version)
}

test('the website and photon sidecar lock only the patched css-what', () => {
  for (const scope of ['website/', 'plugins/platforms/photon/sidecar/']) {
    expect(lockedVersions(scope, 'css-what'), scope).toEqual(['8.1.0'])
  }
})

test('the website build keeps attribute, structural and pseudo selectors', () => {
  const $ = websiteRequire('cheerio').load(html)
  for (const [selector, count] of selectors) expect($(selector), selector).toHaveLength(count)
  expect($('a[title="one"]').attr('href')).toBe('https://a.example/x')
  const { selectAll } = websiteRequire('css-select')
  const { parseDocument } = websiteRequire('htmlparser2')
  const document = parseDocument(html)
  for (const [selector, count] of selectors) {
    expect(selectAll(selector, document.children), selector).toHaveLength(count)
  }
  const { optimize } = websiteRequire('svgo')
  const svg = optimize('<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4" fill="#fff"/></svg>')
  expect(svg.data).toContain('<path')
})

test.skipIf(!sidecarInstalled)('the photon sidecar reads page metadata with the patched engine', () => {
  const $ = sidecarRequire('cheerio').load(
    '<meta property="og:title" content="Title"><a href="/x" rel="nofollow">link</a><p>hello <b>world</b></p>'
  )
  expect($('meta[property="og:title"]').attr('content')).toBe('Title')
  expect($('a[rel="nofollow"]').text()).toBe('link')
  expect($('p b').text()).toBe('world')
})
