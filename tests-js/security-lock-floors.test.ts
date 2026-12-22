import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

import { load } from 'js-yaml'
import { describe, expect, it } from 'vitest'

interface Lockfile {
  packages: Record<string, { version?: string }>
}

const floors: Record<string, string | Record<number, string>> = {
  'body-parser': { 1: '1.20.9' },
  domutils: '4.1.0',
  electron: { 42: '42.11.16' },
  'fast-uri': { 3: '3.1.9' },
  next: { 16: '16.4.5' },
  parse5: { 7: '8.1.1', 8: '8.1.1' },
  plist: '5.0.1',
  'serialize-javascript': { 7: '7.1.3' },
  semver: { 5: '5.7.3', 7: '7.8.6' },
  undici: { 6: '6.29.1', 7: '7.30.1' },
  zod: { 4: '4.6.6' }
}

const locks = [
  'pnpm-lock.yaml',
  'apps/docs/package-lock.json',
  'nix/node-gyp-11-4-0-package-lock.json',
  'scripts/whatsapp-bridge/package-lock.json',
  'plugins/platforms/photon/sidecar/package-lock.json'
]

function atLeast(version: string, floor: string): boolean {
  if (version.includes('-')) {
    return false
  }
  const actual = version.split('.').map(Number)
  const required = floor.split('.').map(Number)

  for (let i = 0; i < 3; i++) {
    if (actual[i] !== required[i]) {
      return actual[i] > required[i]
    }
  }

  return true
}

describe('reviewed dependency advisory boundaries', () => {
  for (const path of locks) {
    it(`keeps every ${path} resolution above its fixed boundary`, () => {
      const contents = readFileSync(fileURLToPath(new URL(`../${path}`, import.meta.url)), 'utf8')
      const lock = (path.endsWith('.yaml') ? load(contents) : JSON.parse(contents)) as Lockfile
      const vulnerable: string[] = []

      for (const [location, metadata] of Object.entries(lock.packages)) {
        const separator = location.lastIndexOf('@')
        const name = path.endsWith('.yaml')
          ? location.slice(0, separator)
          : (location.split('node_modules/').at(-1) ?? '')
        const version = path.endsWith('.yaml') ? location.slice(separator + 1) : metadata.version
        if (!version) {
          continue
        }
        const rule = floors[name]
        const floor = typeof rule === 'string' ? rule : rule?.[Number(version.split('.')[0])]

        if (floor && !atLeast(version, floor)) {
          vulnerable.push(`${location}@${version}`)
        }
      }

      expect(vulnerable).toEqual([])
    })
  }
})
