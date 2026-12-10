import { mkdtempSync, mkdirSync, writeFileSync, rmSync, existsSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { expect, test } from 'vitest'

const requireTests = createRequire(import.meta.url)
const requireDesktop = createRequire(new URL('../apps/desktop/package.json', import.meta.url))

function fixture() {
  const directory = mkdtempSync(path.join(tmpdir(), 'hermes-glob-consumer-'))
  mkdirSync(path.join(directory, 'sub'))
  for (const name of ['a.txt', 'b.js', '.hidden.txt', 'sub/c.txt', 'sub/d.js']) {
    writeFileSync(path.join(directory, name), name)
  }
  return directory
}

test('glob keeps synchronous and asynchronous matching semantics', async () => {
  const directory = fixture()
  const { glob, globSync } = requireTests('glob')
  try {
    const cases = [
      ['**/*.txt', {}, ['a.txt', 'sub/c.txt']],
      ['**/*.{js,txt}', { ignore: 'sub/**' }, ['a.txt', 'b.js']],
      ['**/*.txt', { dot: true }, ['.hidden.txt', 'a.txt', 'sub/c.txt']],
      ['@(a|b).*', {}, ['a.txt', 'b.js']],
      ['missing*.txt', {}, []],
    ]
    for (const [pattern, options, expected] of cases) {
      expect(globSync(pattern, { cwd: directory, ...options }).sort()).toEqual(expected)
      expect((await glob(pattern, { cwd: directory, ...options })).sort()).toEqual(expected)
    }
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('the desktop signing hook and Electron Builder resolve the same signer', () => {
  const requireBuilder = createRequire(requireDesktop.resolve('app-builder-lib'))
  expect(requireDesktop.resolve('@electron/osx-sign')).toBe(requireBuilder.resolve('@electron/osx-sign'))
})

test('Electron Builder preserves root and Windows packaging inputs after the fileOptions migration', async () => {
  const config = requireDesktop('./electron-builder.config.cjs')
  const { normalizeFileOptions } = await import(requireDesktop.resolve('app-builder-lib/internal'))
  const { fileOptions, win, ...root } = config
  const { fileOptions: windowsFiles, ...windowsOptions } = win
  const legacy = { ...root, ...fileOptions, win: { ...windowsOptions, ...windowsFiles } }

  expect(fileOptions.files).toEqual(['dist/**', 'package.json'])
  expect(fileOptions.extraResources).toContainEqual({ from: 'assets/icon.ico', to: 'icon.ico' })
  expect(windowsFiles.extraResources).toContainEqual({ from: 'scripts/update-relaunch-waiter.ps1', to: 'update-relaunch-waiter.ps1' })
  expect(windowsFiles.extraResources).toContainEqual({ from: 'scripts/stage-msix-update.ps1', to: 'stage-msix-update.ps1' })
  expect(normalizeFileOptions(config)).toEqual(normalizeFileOptions(legacy))
})

test('ASAR used by Electron Builder preserves archive metadata and unpacked contents', async () => {
  const directory = fixture()
  const requireBuilder = createRequire(requireDesktop.resolve('app-builder-lib'))
  const asar = await import(requireBuilder.resolve('@electron/asar'))
  try {
    writeFileSync(path.join(directory, 'package.json'), JSON.stringify({ name: 'fixture', version: '1.0.0' }))
    const archive = path.join(directory, 'app.asar')
    // Keep the output outside the walked tree.
    const input = path.join(directory, 'sub')
    writeFileSync(path.join(input, 'package.json'), JSON.stringify({ name: 'fixture', version: '1.0.0' }))
    await asar.createPackageWithOptions(input, archive, { unpack: '**/*.txt' })
    expect(JSON.parse(asar.extractFile(archive, 'package.json').toString()).name).toBe('fixture')
    expect(asar.extractFile(archive, 'c.txt').toString()).toBe('sub/c.txt')
    expect(asar.listPackage(archive)).toContain('/d.js')
    asar.extractAll(archive, path.join(directory, 'extracted'))
    expect(existsSync(path.join(directory, 'extracted/c.txt'))).toBe(true)
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})
