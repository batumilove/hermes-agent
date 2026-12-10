"""Regressions for the three completed PR450 CI failures."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class CIRepairTests(unittest.TestCase):
    def test_tracking_json_uses_explicit_utf8(self):
        """BOM JSON inputs work, and every text open declares an encoding on the exercised CLI paths."""
        script = ROOT / 'scripts/ci/svgr_upstream_tracking.py'
        python = [sys.executable, '-X', 'warn_default_encoding', '-W', 'error::EncodingWarning', str(script)]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            vendor = root / 'website/vendor/svgr-plugin-svgo'
            shutil.copytree(ROOT / 'website/vendor/svgr-plugin-svgo', vendor)
            manifest = json.loads((vendor / 'package.json').read_bytes())
            name = '@svgr/plugin-svgo'
            dependencies = {name: 'file:vendor/svgr-plugin-svgo'}
            inputs = {
                'package.json': {'dependencies': dependencies, 'overrides': {name: '$' + name}},
                'package-lock.json': {'packages': {
                    '': {'dependencies': dependencies},
                    'node_modules/' + name: {'resolved': 'vendor/svgr-plugin-svgo', 'link': True},
                    'vendor/svgr-plugin-svgo': {key: manifest[key] for key in ('name', 'version', 'dependencies')},
                }},
            }
            for name, data in inputs.items():
                (root / 'website' / name).write_text(json.dumps(data), encoding='utf-8-sig')
            for name in ('TRACKING.json', 'SOURCE.json'):
                path = vendor / name
                path.write_text(path.read_text(encoding='utf-8'), encoding='utf-8-sig')
            staged = subprocess.run([*python, 'stage', '--root', str(root)],
                                    capture_output=True, text=True, encoding='utf-8', check=False)
            self.assertEqual(staged.returncode, 0, staged.stderr)
            projection = json.loads(Path(staged.stdout.strip()).read_text(encoding='utf-8'))
            self.assertEqual(projection['packages']['node_modules/@svgr/plugin-svgo']['name'], '@svgr/plugin-svgo')
            results = root / 'results.json'
            results.write_text('{"results": []}', encoding='utf-8-sig')
            checked = subprocess.run([*python, 'check', '--exit-code', '0', '--results', str(results)],
                                     capture_output=True, text=True, encoding='utf-8', check=False)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn('zero findings', checked.stdout)

    def test_scanners_use_runner_uid_readonly_source(self):
        workflow = (ROOT / '.github/workflows/osv-scanner.yml').read_text(encoding='utf-8-sig')
        self.assertEqual(workflow.count('--user "$(id -u):$(id -g)"'), 3)
        self.assertEqual(workflow.count('-v "$PWD:/src:ro"'), 3)
        self.assertEqual(workflow.count('-v "$RUNNER_TEMP/osv-output:/output"'), 3)
        self.assertIn('--fail-on-vuln=true', workflow)
        self.assertNotIn('chmod 777', workflow)

    def test_qualification_alias_preserves_automation_identity(self):
        result = subprocess.run(['git', 'check-mailmap', 'Local Qualification <local-qualification@invalid>'], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
        self.assertEqual(result.stdout.strip(), 'Hermes Agent <hermes@local>')
        self.assertTrue((ROOT / 'contributors/emails/local-qualification@invalid').is_file())


if __name__ == '__main__':
    unittest.main()
