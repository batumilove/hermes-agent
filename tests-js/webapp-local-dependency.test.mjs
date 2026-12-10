import { execFileSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'

import { expect, test } from 'vitest'

import { prepareWebappWorkspace } from '../apps/desktop/scripts/build-webapp.mjs'
import { sourceHash } from '../scripts/build/freshness.mjs'
import { pnpmCommand, prepareNodeDependencies } from '../scripts/build/node-deps.mjs'

test('the private Webapp workspace installs and tracks vendored file dependencies', () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'webapp-local-package-')))
  const source = join(root, 'source')
  const workspace = join(root, 'workspace')
  const env = { ...process.env, pnpm_config_offline: 'true', pnpm_config_store_dir: join(root, 'store'),
    pnpm_config_cache_dir: join(root, 'cache'), pnpm_config_state_dir: join(root, 'state') }
  const put = (name, contents) => {
    const target = join(source, name)
    mkdirSync(dirname(target), { recursive: true })
    writeFileSync(target, contents)
  }

  try {
    put('package.json', JSON.stringify({
      name: 'webapp-fixture', private: true,
      dependencies: { 'fixture-matcher': 'file:vendor/npm/matcher' }
    }))
    put('pnpm-workspace.yaml', 'packages:\n  - apps/*\n')
    put('apps/desktop/package.json', '{"name":"desktop-fixture","version":"1.0.0"}')
    put('vendor/npm/matcher/package.json', '{"name":"fixture-matcher","version":"1.0.0","main":"index.cjs"}')
    put('vendor/npm/matcher/index.cjs', 'module.exports = "vendored matcher"')
    const pnpm = pnpmCommand()
    execFileSync(pnpm, ['install', '--lockfile-only', '--ignore-scripts', '--offline'], {
      cwd: source, env, stdio: 'pipe'
    })
    const version = execFileSync(pnpm, ['--version'], { cwd: source, encoding: 'utf8' }).trim()
    put('pm/lock.json', JSON.stringify({ schema: 1, packages: { pnpm: { version, artifacts: {} } } }))

    prepareWebappWorkspace({ source, workspace,
      prepare: options => prepareNodeDependencies({ ...options, env: { ...options.env, ...env } }) })
    const loaded = execFileSync(process.execPath, ['-e', 'process.stdout.write(require("fixture-matcher"))'], {
      cwd: workspace, encoding: 'utf8'
    })
    expect(loaded).toBe('vendored matcher')
    expect(readFileSync(join(workspace, 'vendor/npm/matcher/index.cjs'), 'utf8')).toContain('vendored matcher')
    const before = sourceHash(source, 'webapp')
    put('vendor/npm/matcher/index.cjs', 'module.exports = "updated matcher"')
    expect(sourceHash(source, 'webapp')).not.toBe(before)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
}, 30_000)
