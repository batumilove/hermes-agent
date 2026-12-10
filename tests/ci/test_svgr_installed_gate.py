"""Execute the scan workflow's retained custody and consumer gate boundaries."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

pytest_plugins = ("tests.ci.test_svgr_supported_topology",)


ROOT = Path(__file__).resolve().parents[2]


def scan_steps():
    return yaml.safe_load((ROOT/'.github/workflows/osv-scanner.yml').read_text())['jobs']['scan']['steps']


@pytest.mark.platforms('posix')
def test_workflow_installs_and_checks_surviving_consumers_before_projection(tmp_path):
    steps = scan_steps()
    calls = tmp_path/'calls.jsonl'
    binary = tmp_path/'pnpm'
    binary.write_text(
        f'#!{sys.executable}\n'
        'import json, os, sys\n'
        'with open(os.environ["CALLS"], "a") as stream: stream.write(json.dumps(sys.argv[1:])+"\\n")\n'
    )
    binary.chmod(0o700)
    labels = [step.get('name') for step in steps]
    setup = steps[labels.index('Set up the locked derivative verification toolchain')]
    assert setup['uses'] == './.github/actions/setup-pm'
    assert setup['with']['toolchain'] == 'all'
    assert setup['with']['extras'] == '[]'
    install = labels.index('Clean install surviving derivative consumers with lifecycle scripts suppressed')
    verify = labels.index('Verify installed braces consumers')
    stage = labels.index('Validate historical derivative custody and stage original upstream identity')
    assert install < verify < stage < labels.index('Enforce original SVGR upstream advisory scan')
    for index in (install, verify):
        step = steps[index]
        assert not step.get('if') and not step.get('continue-on-error')
        result = subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', step['run']], cwd=tmp_path,
            env={**os.environ, 'PATH': f'{tmp_path}{os.pathsep}{os.defpath}', 'CALLS': str(calls)},
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in calls.read_text().splitlines()] == [
        ['install', '--frozen-lockfile', '--ignore-scripts', '--filter', '{./tests-js}...'],
        ['--dir', 'tests-js', 'exec', 'vitest', 'run', 'braces-depth-guard.test.mjs'],
    ]


@pytest.mark.platforms('posix')
def test_workflow_stage_executes_real_custody_validation(retired_root):
    scripts = retired_root/'scripts/ci'
    scripts.mkdir(parents=True)
    (scripts/'svgr_upstream_tracking.py').symlink_to(ROOT/'scripts/ci/svgr_upstream_tracking.py')
    step = next(step for step in scan_steps() if step.get('name') ==
                'Validate historical derivative custody and stage original upstream identity')
    assert not step.get('if') and not step.get('continue-on-error')

    def run():
        return subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', step['run']], cwd=retired_root,
            env={**os.environ, 'HERMES_PYTHON': sys.executable},
            capture_output=True, text=True, check=False,
        )

    result = run()
    assert result.returncode == 0, result.stderr
    projection = retired_root/'.osv-lockfiles/svgr-upstream/package-lock.json'
    assert projection.is_file()
    projection.unlink()
    payload = retired_root/'website/vendor/svgr-plugin-svgo/dist/index.js'
    payload.write_bytes(payload.read_bytes()+b'tamper')
    assert run().returncode != 0
    assert not projection.exists()
