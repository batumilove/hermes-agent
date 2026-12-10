"""Retired website reconciliation retains custody and rejects mixed graphs."""
import importlib.util
import json
from pathlib import Path
import shutil

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('tracking_supported', ROOT/'scripts/ci/svgr_upstream_tracking.py')
assert spec and spec.loader
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@pytest.fixture
def retired_root(tmp_path):
    root = tmp_path.resolve()
    shutil.copytree(ROOT/'website/vendor', root/'website/vendor')
    lock = yaml.safe_load((ROOT/'pnpm-lock.yaml').read_text())
    manifests = [f'{name}/package.json' for name in lock['importers']]
    for name in (*manifests, 'pnpm-workspace.yaml', 'pnpm-lock.yaml',
                 'apps/docs/package.json', 'apps/docs/package-lock.json'):
        destination = root/name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/name, destination)
    return root


def test_retired_graph_keeps_historical_projection(retired_root):
    projection = m.stage(retired_root, installed=True)
    package = json.loads(projection.read_text())['packages']['node_modules/@svgr/plugin-svgo']
    assert package['name'] == m.NAME
    assert package['integrity'] == m.INTEGRITY
    payload = retired_root/'website/vendor/svgr-plugin-svgo/dist/index.js'
    payload.write_bytes(payload.read_bytes() + b'tamper')
    with pytest.raises(ValueError, match='payload hash drift'):
        m.stage(retired_root, installed=True)


@pytest.mark.parametrize(('name', 'mutation'), [
    ('package.json', {'dependencies': {m.NAME: 'file:website/vendor/svgr-plugin-svgo'}}),
    ('tests-js/package.json', {'devDependencies': {'@svgr/core': '8.1.0'}}),
    ('apps/docs/package.json', {'overrides': {m.NAME: '$'+m.NAME}}),
    ('apps/docs/package-lock.json', {'packages': {'node_modules/@svgr/webpack': {'version': '8.1.0'}}}),
    ('pnpm-workspace.yaml', {'overrides': {m.NAME: 'file:website/vendor/svgr-plugin-svgo'}}),
    ('pnpm-lock.yaml', {'packages': {'@svgr/core@8.1.0': {}}}),
    ('pnpm-lock.yaml', {'snapshots': {'consumer@1.0.0': {'dependencies': {'alias': 'file:website/vendor/svgr-plugin-svgo'}}}}),
])
def test_retired_graph_rejects_active_references(retired_root, name, mutation):
    path = retired_root/name
    yaml_file = path.suffix == '.yaml'
    data = yaml.safe_load(path.read_text()) if yaml_file else json.loads(path.read_text())
    for key, value in mutation.items():
        data.setdefault(key, {}).update(value)
    path.write_text(yaml.safe_dump(data) if yaml_file else json.dumps(data))
    with pytest.raises(ValueError, match='retired SVGR'):
        m.stage(retired_root, installed=True)


@pytest.mark.parametrize('name', [
    'website/node_modules/@svgr/plugin-svgo',
    'apps/docs/node_modules/@svgr/webpack',
    'tests-js/node_modules/@svgr/core',
    'node_modules/.pnpm/@svgr+plugin-svgo@8.1.0/node_modules/@svgr/plugin-svgo',
])
def test_retired_graph_rejects_even_dangling_installed_slots(retired_root, name):
    slot = retired_root/name
    slot.parent.mkdir(parents=True)
    slot.symlink_to('/missing')
    with pytest.raises(ValueError):
        m.stage(retired_root, installed=True)


def test_retired_graph_requires_complete_current_inputs(retired_root):
    (retired_root/'website/package-lock.json').write_text('{"packages": {}}')
    with pytest.raises(ValueError, match='retired website lock'):
        m.stage(retired_root)
    (retired_root/'website/package-lock.json').unlink()
    (retired_root/'apps/docs/package-lock.json').unlink()
    with pytest.raises(FileNotFoundError):
        m.stage(retired_root)


def test_docs_lock_root_must_match_manifest(retired_root):
    path = retired_root/'apps/docs/package-lock.json'
    lock = json.loads(path.read_text())
    lock['packages']['']['dependencies']['next'] = '*'
    path.write_text(json.dumps(lock))
    with pytest.raises(ValueError, match='docs root lock dependency drift'):
        m.stage(retired_root)
