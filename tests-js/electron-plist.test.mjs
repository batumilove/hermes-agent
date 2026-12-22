import { mkdtemp, rm } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { expect, test } from 'vitest'

const desktop = createRequire(new URL('../apps/desktop/package.json', import.meta.url))
const builder = createRequire(desktop.resolve('app-builder-lib'))

test('Electron tools preserve binary data and dates when updating a property list', async () => {
  const path = join(dirname(desktop.resolve('app-builder-lib')), 'util/mac/plist.js')
  const { parsePlistFile, savePlistFile } = await import(pathToFileURL(path).href)
  const directory = await mkdtemp(join(tmpdir(), 'hermes-plist-'))
  try {
    const file = join(directory, 'Info.plist')
    const data = { items: [{ bytes: Buffer.from([0, 1, 255]), date: new Date('2026-01-01T00:00:00Z') }] }
    await savePlistFile(file, data)
    // The builder sorts ordinary dictionaries. A plain Uint8Array would turn
    // into a dictionary of byte indices on its second write.
    await savePlistFile(file, await parsePlistFile(file))
    expect(await parsePlistFile(file)).toStrictEqual(data)
    for (const entry of [desktop.resolve('@electron/osx-sign'), builder.resolve('@electron/universal')]) {
      const module = createRequire(entry).resolve('plist')
      const { default: plist } = await import(pathToFileURL(module).href)
      expect(plist.parse(plist.build(data))).toStrictEqual(data)
    }
  } finally {
    await rm(directory, { recursive: true, force: true })
  }
})
