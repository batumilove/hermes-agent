// Run after pnpmConfigHook's frozen offline install in the filtered workspace.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pipeline } from 'node:stream/promises';

const root = resolve(process.argv[2]);
const requireRoot = createRequire(join(root, 'package.json'));
const requireTests = createRequire(join(root, 'tests-js/package.json'));
const lock = requireRoot('js-yaml').load(readFileSync(join(root, 'pnpm-lock.yaml'), 'utf8'));

for (const [id, { resolution }] of Object.entries(lock.packages)) {
  if (!resolution.tarball?.startsWith('file:')) continue;
  const archive = readFileSync(join(root, resolution.tarball.slice(5)));
  const [algorithm, digest] = resolution.integrity.split('-');
  assert.equal(createHash(algorithm).update(archive).digest('base64'), digest, id);
}

// The dependency is called "braces" by consumers even when its manifest is
// scoped. Read its identity from the lock instead of assuming an upstream name.
for (const name of ['micromatch', 'chokidar']) {
  const consumer = createRequire(requireTests.resolve(`${name}/package.json`));
  const manifest = consumer('braces/package.json');
  const consumerVersion = requireTests(`${name}/package.json`).version;
  const reference = lock.snapshots[`${name}@${consumerVersion}`].dependencies.braces;
  const id = lock.packages[reference] ? reference : `braces@${reference}`;
  const selected = lock.packages[id];
  assert.equal(manifest.name, id.slice(0, id.lastIndexOf('@')));
  assert.equal(manifest.version, selected.version ?? reference);
  assert.deepEqual(consumer('braces').expand('file-{1..3}.txt'), [
    'file-1.txt', 'file-2.txt', 'file-3.txt',
  ]);
  if (selected.resolution.tarball?.startsWith('file:')) {
    assert.throws(() => consumer('braces')('{'.repeat(129) + 'a,b' + '}'.repeat(129)), {
      code: 'ERR_BRACES_MAX_DEPTH',
    });
  }
}

for (const name of ['minimatch', 'tar']) {
  const reference = lock.importers['.'].dependencies[name].version;
  const selected = lock.packages[reference] ?? lock.packages[`${name}@${reference}`];
  const installed = requireRoot(`${name}/package.json`);
  const expected = selected.resolution.directory
    ? JSON.parse(readFileSync(join(root, selected.resolution.directory, 'package.json'), 'utf8'))
    : { name, version: reference };
  assert.equal(installed.name, expected.name);
  assert.equal(installed.version, expected.version);
}

const minimatch = requireRoot('minimatch');
assert.equal(minimatch('docs/guide.md', '**/*.{md,mdx}'), true);
assert.deepEqual(minimatch.match(['a.md', 'b.txt'], '*.md'), ['a.md']);

// Exercise the stream adapter with a real archive, including its registry
// dependency: merely loading the local package cannot prove that it works.
const tar = requireRoot('tar');
const work = mkdtempSync(join(tmpdir(), 'hermes-nix-local-inputs-'));
try {
  const output = join(work, 'unpacked');
  mkdirSync(output);
  writeFileSync(join(work, 'input.txt'), 'offline local package round trip\n');
  const archive = await tar.create({ cwd: work, gzip: true }, ['input.txt']);
  await pipeline(archive, tar.extract({ cwd: output }));
  assert.equal(readFileSync(join(output, 'input.txt'), 'utf8'), 'offline local package round trip\n');
} finally {
  rmSync(work, { recursive: true, force: true });
}

console.log('PASS: locked local archives and installed braces, minimatch and tar consumers');
