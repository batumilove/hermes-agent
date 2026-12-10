import { createReadStream } from 'node:fs'
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { expect, test } from 'vitest'

const requireDesktop = createRequire(new URL('../apps/desktop/package.json', import.meta.url))
const requireRebuild = createRequire(requireDesktop.resolve('@electron/rebuild'))
const requireNodeGyp = createRequire(requireRebuild.resolve('node-gyp/package.json'))
const tar = requireNodeGyp('tar')

test('native installers can stream a header archive through the patched tar engine', async () => {
  const folder = await mkdtemp(join(tmpdir(), 'hermes-native-tar-'))
  try {
    const input = join(folder, 'source')
    const output = join(folder, 'headers')
    const archive = join(folder, 'headers.tar.gz')
    await mkdir(input)
    await mkdir(output)
    await writeFile(join(input, 'node.h'), 'header fixture')
    await writeFile(join(input, 'README'), 'skip fixture')
    await tar.create({ cwd: folder, file: archive, gzip: true }, ['source'])
    await pipeline(
      createReadStream(archive),
      tar.extract({ cwd: output, strip: 1, filter: name => name.endsWith('node.h') })
    )
    expect(await readFile(join(output, 'node.h'), 'utf8')).toBe('header fixture')
    await expect(readFile(join(output, 'README'))).rejects.toMatchObject({ code: 'ENOENT' })
  } finally {
    await rm(folder, { recursive: true, force: true })
  }
})

test('a malformed archive rejects the installer pipeline', async () => {
  await expect(pipeline(Readable.from(['not an archive']), tar.extract({ strict: true }))).rejects.toThrow()
})
