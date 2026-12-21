import { once } from 'node:events'
import { createReadStream } from 'node:fs'
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import { buffer } from 'node:stream/consumers'
import { pipeline } from 'node:stream/promises'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { gzipSync } from 'node:zlib'
import { expect, onTestFinished, test } from 'vitest'

const requireDesktop = createRequire(new URL('../apps/desktop/package.json', import.meta.url))
const requireRebuild = createRequire(requireDesktop.resolve('@electron/rebuild'))
const requireNodeGyp = createRequire(requireRebuild.resolve('node-gyp/package.json'))
const tar = requireNodeGyp('tar')

async function npmTar(folder) {
  // PM installs its adapter beside the same pinned engine that native builds use.
  const engine = createRequire(requireNodeGyp.resolve('tar')).resolve('tar-modern')
  const adapter = join(folder, 'index.cjs')
  await copyFile(new URL('../pm/npm-tar.cjs', import.meta.url), adapter)
  await writeFile(join(folder, 'engine.js'), `module.exports = require(${JSON.stringify(engine)})\n`)
  return requireNodeGyp(adapter)
}

async function fixture(consumer) {
  const folder = await mkdtemp(join(tmpdir(), 'hermes-tar-stream-'))
  onTestFinished(() => rm(folder, { recursive: true, force: true }))
  const adapter = consumer === 'npm' ? await npmTar(folder) : tar
  await writeFile(join(folder, 'README'), 'fixture')
  const archive = await buffer(tar.create({ cwd: folder }, ['README']))
  // Skip filesystem writes so the reader can reach EOF in the first turn.
  const firstEntry = Promise.withResolvers()
  const sink = adapter.extract({
    cwd: folder,
    strict: true,
    filter() {
      firstEntry.resolve()
      return false
    }
  })
  return { archive, sink, seen: firstEntry.promise }
}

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

test.each(['npm', 'node-gyp'])('%s accepts padding after the tar reader reaches EOF', async consumer => {
  const { archive, sink } = await fixture(consumer)
  let ends = 0
  sink.on('end', () => { ends++ })
  async function* padded() {
    yield archive
    // The last block can arrive after the engine returns its input iterator.
    await nextTurn()
    expect(ends).toBe(0)
    yield Buffer.alloc(8192)
    yield Buffer.alloc(128 * 1024)
  }
  await pipeline(Readable.from(padded()), sink)
  expect(ends).toBe(consumer === 'npm' ? 1 : 0)
})

test.each(['npm', 'node-gyp'])('%s accepts late chunks of a valid gzip stream', async consumer => {
  const { archive, sink, seen } = await fixture(consumer)
  // Keep enough compressed bytes after the terminator for separate writes.
  const tgz = gzipSync(Buffer.concat([archive, Buffer.alloc(256 * 1024)]), { level: 0 })
  async function* chunks() {
    yield tgz.subarray(0, 8192)
    await seen
    await nextTurn()
    yield tgz.subarray(8192, 16384)
    await nextTurn()
    yield tgz.subarray(16384, 24576)
    yield tgz.subarray(24576)
  }
  await pipeline(Readable.from(chunks()), sink)
})

test('npm does not report success when cancelled during finalization', async () => {
  const { archive, sink } = await fixture('npm')
  let ended = false
  sink.on('end', () => { ended = true })
  sink.write(archive)
  await nextTurn()
  const closed = once(sink, 'close')
  sink.end()
  sink.destroy()
  await closed
  await nextTurn()
  expect(ended).toBe(false)
})

test.each(['npm', 'node-gyp'])('%s rejects malformed archives', async consumer => {
  const { sink } = await fixture(consumer)
  await expect(pipeline(Readable.from(['not an archive']), sink)).rejects.toMatchObject({ code: 'TAR_BAD_ARCHIVE' })
})
