"""Run the standalone tag diagnostics renderer against a disposable R2 transport."""
import json
import shlex
import sys

import pytest

from scripts.releases import lanes, r2, stable
from tests.ci.desktop_release_roles import (
    CANARY_TAG, ROOT, gate, load, needs_of, selection_gates, termux_builder,
)
from tests.ci.test_commit_build_staging import shell_step
from tests.ci.test_desktop_release_tag_admission import _workflow

pytest_plugins = ("tests.scripts.test_release_r2",)


@pytest.mark.parametrize("gh_available", [False, True])
def test_admitted_failure_publishes_tag_info_without_promoting_channel(tmp_path, r2_server, gh_available):
    jobs = _workflow()["jobs"]
    gates = selection_gates(jobs)
    # Archived workflow results still carry the retired publisher's name.
    windows_publisher = "publish-win32-updater"
    termux = termux_builder(jobs)
    # 1011994146 retired direct-tag dispatch admission and the summary job's env wiring;
    # claim admission and candidate gates now own publication, while this CLI still renders diagnostics.

    tag = CANARY_TAG
    run_url = "https://github.example/o/r/actions/runs/12345"
    base = f"http://127.0.0.1:{r2_server.server_port}/hermes-releases"
    channel_key = "releases/canary/index.html"
    previous = b'<meta name="hermes-build" content="v0.27.0+canary.20260817T101010Z">'
    r2_server.store[channel_key] = (previous, "text/html")
    helper = tmp_path / "bin"
    helper.mkdir()
    gh = helper / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"sys.exit(1) if not {gh_available!r} else None\n"
        "if sys.argv[1:3] == ['release', 'view']:\n"
        "    print(json.dumps({'body': '<!-- HERMES_BUILDS_TABLE -->'}))\n"
        "elif sys.argv[1:3] == ['release', 'edit']:\n"
        "    assert 'Build incomplete' in sys.stdin.read()\n"
        "else: raise AssertionError(sys.argv)\n",
        encoding="utf-8",
    )
    # Use a shell trampoline for interpreters whose full Nix path exceeds
    # the host's shebang limit.
    driver = helper / "gh-driver.py"
    gh.rename(driver)
    gh.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(driver))} "$@"\n')
    gh.chmod(0o755)
    needs = {name: {"result": "success"} for name in ["validate", *gates.values(), termux, windows_publisher]}
    for name in [*gates.values(), termux]:
        needs[name]["result"] = "failure"
    needs[windows_publisher]["result"] = "skipped"
    result = shell_step(tmp_path, r2_server, None, None, {
        "HERMES_PAYLOAD_TAG": tag, "GITHUB_REPOSITORY": "o/r",
        "RUN_URL": run_url,
        "RELEASE_NEEDS": json.dumps(needs), "CLOUDFLARE_R2_PUBLIC_URL": base,
        "CLOUDFLARE_R2_ACCOUNT_ID": "loopback", "CLOUDFLARE_R2_ACCESS_KEY_ID": "test-inert",
        "CLOUDFLARE_R2_SECRET_ACCESS_KEY": "test-inert", "CLOUDFLARE_R2_BUCKET": "hermes-releases",
    }, script='python3 scripts/render-builds-table.py '
              '--tag "$HERMES_PAYLOAD_TAG" --repo "$GITHUB_REPOSITORY" --run-url "$RUN_URL"')
    assert (result.returncode == 0) is gh_available, result.stdout + result.stderr
    key = f"releases/tag/{tag}/index.html"
    assert key in r2_server.store, result.stdout + result.stderr
    page = r2_server.store[key][0].decode()
    release_url = r2.public_url_for("https://github.com/o/r/releases/tag", tag)
    assert f'href="{release_url}"' in page
    assert "Build incomplete" in page
    assert f"{gates['win32-x64']} (failure)" in page and f"{windows_publisher} (skipped)" in page
    assert "No downloadable artifacts" in page
    for name, info in needs.items():
        if info["result"] != "success" and not any(marker in name for marker in ("win32", "termux")):
            assert f'<td>{name} ({info["result"]})</td><td><a href="{run_url}">View build run</a>' in page
    assert base not in page
    assert r2.public_url_for(base, key) in result.stdout
    assert r2_server.store[channel_key][0] == previous
    assert set(r2_server.store) == {channel_key, key}

    # The current candidate gate must still refuse a failed or skipped macOS prerequisite,
    # regardless of whether diagnostics rendered successfully.
    stable_jobs = load(ROOT / ".github/workflows/stable-release.yml")["jobs"]
    candidate = stable_jobs["candidate-manifest"]
    assert candidate["env"]["RELEASE_NEEDS"] == "${{ toJSON(needs) }}"
    required = needs_of(candidate)
    needs = {name: {"result": result} for name, result in stable.gate_expectations(required, lanes.DEFAULT).items()}
    publisher = stable_jobs["publish-canary"]
    publication_needs = {name: {"result": "success", "outputs": {}} for name in needs_of(publisher)}
    publication_needs["admit"]["outputs"] = {
        "jobs": json.dumps({"publish-canary": True}), "require-green": "false",
    }
    for state in ("failure", "skipped", "success"):
        needs["candidates-darwin-arm64"]["result"] = state
        if state == "success":
            stable.require_gate(needs, required, lanes=lanes.DEFAULT)
        else:
            with pytest.raises(ValueError, match=f"candidates-darwin-arm64={state}"):
                stable.require_gate(needs, required, lanes=lanes.DEFAULT)
        publication_needs["candidate-manifest"]["result"] = state
        assert gate(publisher["if"], {}, publication_needs) is (state == "success")
    publication_needs["admit"]["outputs"]["jobs"] = json.dumps({"publish-canary": False})
    assert not gate(publisher["if"], {}, publication_needs)
