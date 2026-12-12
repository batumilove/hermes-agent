"""Execute native receipt staging and protected canary publication with local Git and HTTP only.

The packages and codesign/GitHub executables are transport fixtures, not native
qualification. No admission, metadata recorder or channel publisher is mocked.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import plistlib
import runpy
import shlex
import subprocess
import sys
import urllib.request
import zipfile

import hermes_yaml
import pytest

from hermes_cli.release_channels import ChannelReader
from hermes_cli.update_channel import artifact_version
from scripts.releases import channel_releases, handoff, lanes as lane_set, r2
from scripts.releases.channels import preview_identity
from tests.ci.desktop_release_roles import commit_claim_stagers, native_builds, stage_step
from tests.ci.test_desktop_release_tag_admission import _git, _seed_repo

pytest_plugins = ("tests.scripts.test_release_r2",)

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.platforms("posix")


def workflow_jobs():
    return hermes_yaml.safe_load((ROOT / ".github/workflows/desktop-bundled-release.yml").read_text())["jobs"]


def canary_job():
    return hermes_yaml.safe_load((ROOT / ".github/workflows/stable-release.yml").read_text())["jobs"]["publish-canary"]


def step_script(job, name):
    return next(step["run"] for step in job["steps"] if step.get("name") == name)


def _canary_claim(commit):
    return json.dumps({"schema": 1, "kind": "canary", "version": "0.1.2", "commit": commit,
                       "lanes": sorted(lane_set.CANARY), "lanesRevision": lane_set.LANES_REVISION,
                       "requireGreen": True})


def _version(tag: str) -> str:
    """The version a fixture tag's packages carry (empty for a tagless commit build)."""
    from hermes_cli.update_channel import release_version

    return release_version(tag) or ""


RECORD_STEP = "Record macOS release metadata"


def record_steps(job):
    """The macOS leg's own metadata record step (it runs on the Mac, before the stage step)."""
    return [step for step in job["steps"] if step.get("name") == RECORD_STEP]


def stage_script(target, mode):
    """The tag/commit receipt stage of the native build leg for *target*, after its record step."""
    jobs = workflow_jobs()
    job = jobs[native_builds(jobs)[(target, mode)]]
    return "\n".join([*(step["run"] for step in record_steps(job)), stage_step(job)["run"]])


@pytest.fixture
def canary(tmp_path, r2_server, monkeypatch):
    _, clone = _seed_repo(tmp_path)
    commit = _git("rev-parse", "HEAD", cwd=clone)
    tag = "canary.20260913T001000Z-v0.1.2"
    _git("tag", "-a", tag, "-m", _canary_claim(commit), cwd=clone)
    tag_object = _git("rev-parse", f"{tag}^{{tag}}", cwd=clone)
    _git("push", "origin", tag, cwd=clone)
    desktop = clone / "apps/desktop"
    desktop.mkdir(parents=True)
    (desktop / "product-identity.cjs").symlink_to(ROOT / "apps/desktop/product-identity.cjs")
    monkeypatch.chdir(clone)
    identity = channel_releases.product_identity(tag)
    windows_version = subprocess.check_output([
        "node", "--input-type=module", "-e",
        f"import {{nativeQuad}} from {json.dumps((ROOT / 'scripts/msix-shared.mjs').as_uri())};"
        f"console.log(nativeQuad({json.dumps(tag)}, Date.parse('2026-09-13T00:10:00Z') / 1000))",
    ], text=True).strip()
    assert windows_version == "26.913.0.1000"
    tools = tmp_path / "tools"
    tools.mkdir()
    base = "https://releases.fixture.invalid"
    # Preserve the public HTTPS origin checks while serving every byte on loopback.
    transport = tools / "public_transport.py"
    transport.write_text(
        "import http.client\n"
        "import urllib.request\n"
        "from scripts.releases import r2\n"
        "original_open = urllib.request.OpenerDirector.open\n"
        "def local_open(opener, request, *args, **kwargs):\n"
        "    url = request.full_url if isinstance(request, urllib.request.Request) else request\n"
        f"    if not url.startswith({base + '/'!r}):\n"
        "        return original_open(opener, request, *args, **kwargs)\n"
        f"    local = 'http://127.0.0.1:{r2_server.server_port}/hermes-releases' + url[{len(base)}:]\n"
        "    if isinstance(request, urllib.request.Request):\n"
        "        local = urllib.request.Request(local, data=request.data,\n"
        "                                       headers=dict(request.header_items()), method=request.get_method())\n"
        "    response = original_open(opener, local, *args, **kwargs)\n"
        "    response.url = url\n"
        "    return response\n"
        "original_connection = r2._connection\n"
        "class BucketConnection(http.client.HTTPConnection):\n"
        "    def request(self, method, path, *args, **kwargs):\n"
        "        return super().request(method, '/hermes-releases' + path, *args, **kwargs)\n"
        "def local_connection(url, timeout):\n"
        f"    if url.startswith({base + '/'!r}):\n"
        f"        return BucketConnection('127.0.0.1', {r2_server.server_port}, timeout=timeout)\n"
        "    return original_connection(url, timeout)\n"
    )
    local_transport = runpy.run_path(str(transport))
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", local_transport["local_open"])
    monkeypatch.setattr(r2, "_connection", local_transport["local_connection"])
    monkeypatch.setenv("CLOUDFLARE_R2_PUBLIC_URL", base)
    driver = tools / "driver.py"
    # Simulate bare bootstrap Python (stdlib only): block ruamel imports unless the workflow step
    # explicitly provisions ruamel.yaml through scripts.ci.python_packages.
    driver.write_text(
        "import importlib.abc, runpy, sys\n"
        "import urllib.request\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from scripts.releases import r2\n"
        f"local_transport = runpy.run_path({str(transport)!r})\n"
        "urllib.request.OpenerDirector.open = local_transport['local_open']\n"
        "r2._connection = local_transport['local_connection']\n"
        f"r2.s3_endpoint=lambda _: 'http://127.0.0.1:{r2_server.server_port}'\n"
        "args = sys.argv[1:]\n"
        "with_ruamel = False\n"
        "if args[:2] == ['-m', 'scripts.ci.python_packages']:\n"
        "    sep = args.index('--')\n"
        "    assert any(r.startswith('ruamel.yaml==') for r in args[2:sep]), args[2:sep]\n"
        "    with_ruamel = True\n"
        "    args = args[sep + 1:]\n"
        "if not with_ruamel:\n"
        "    class _BlockRuamel(importlib.abc.MetaPathFinder):\n"
        "        def find_spec(self, fullname, path, target=None):\n"
        "            if fullname == 'ruamel' or fullname.startswith('ruamel.'):\n"
        "                raise ModuleNotFoundError(\"No module named 'ruamel'\", name='ruamel')\n"
        "            return None\n"
        "    sys.meta_path.insert(0, _BlockRuamel())\n"
        "sys.argv = args[1:]\n"
        "assert args[0] == '-m', args\n"
        "runpy.run_module(args[1], run_name='__main__')\n"
    )
    python = tools / "python"
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(driver))} \"$@\"\n")
    python.chmod(0o755)
    release_state = tmp_path / "github-release.json"
    release_state.write_text(json.dumps({"tagName": tag, "isDraft": False, "isPrerelease": True}))
    gh = tools / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport json,os,sys\nfrom pathlib import Path\n"
        "args=sys.argv[1:]\nstate=Path(os.environ['FIXTURE_RELEASE'])\n"
        "if args[:1]==['api']: print('main')\n"
        "elif args[:2]==['release','view']: print(state.read_text())\n"
        "elif args[:2]==['release','edit']:\n"
        " data=json.loads(state.read_text());data['isDraft']=False;state.write_text(json.dumps(data))\n"
        "else: raise SystemExit('unexpected gh call: '+repr(args))\n"
    )
    gh.chmod(0o755)
    # Only the signing command is a fixture boundary; real macOS CI owns its proof.
    codesign = tools / "codesign"
    codesign.write_text('#!/bin/sh\nprintf "TeamIdentifier=ABCDEFGHIJ\\n" >&2\n')
    codesign.chmod(0o755)
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
           "FIXTURE_RELEASE": str(release_state), "FIXTURE_WINDOWS_VERSION": windows_version, "GITHUB_ACTIONS": "true",
           "GITHUB_WORKSPACE": str(clone),
           "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "NousResearch/hermes-agent",
           "GITHUB_WORKFLOW_REF": "NousResearch/hermes-agent/.github/workflows/stable-release.yml@refs/heads/main",
           "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": commit,
           "RELEASE_TAG": tag, "TAG": tag, "HERMES_PAYLOAD_TAG": tag,
           "HERMES_ARCHIVE_TAG": "",
           "RELEASE_TAG_OBJECT": tag_object,
           "RELEASE_COMMIT": commit, "RELEASE_PHASE": "", "HERMES_DESKTOP_VARIANT": "bundled",
           "HERMES_BUILD_COMMIT": "", "CHANNEL_BUILD": "", "R2_DISPOSABLE_RUN": "",
           "CLOUDFLARE_R2_PUBLIC_URL": base,
           "REQUIRE_GREEN": "true",
           "RELEASE_NEEDS": json.dumps({name: {"result": "success"} for name in canary_job()["needs"]})}

    def run(script, **overrides):
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=clone,
                              env={**env, **overrides}, capture_output=True, text=True, timeout=60, check=False)

    return clone, identity, env, run


def native_leg(root, identity, env, platform, arch, *, channel_request: dict | None = None):
    root.mkdir(parents=True, exist_ok=True)
    version = channel_request["version"] if channel_request is not None else _version(env["RELEASE_TAG"])
    file_version = artifact_version(version)
    stamp = (
        {"source": "channel-build", "channelBuild": channel_request, "commit": env["RELEASE_COMMIT"], "tag": None}
        if channel_request is not None
        else {"tag": env["RELEASE_TAG"], "commit": env["RELEASE_COMMIT"], "baseVersion": version}
    )
    artifact = identity["artifactNamePascal"]
    if platform == "win32":
        (root / f"version-info-{arch}.json").write_text(json.dumps({
            "productVersion": env["FIXTURE_WINDOWS_VERSION"],
        }))
        with zipfile.ZipFile(root / f"{artifact}-{file_version}-win-{arch}.msix", "w") as package:
            package.writestr("AppxManifest.xml", f'<Package><Identity Name="{identity["msixAppIdWithOrg"]}" Publisher="CN=Fixture" Version="{env["FIXTURE_WINDOWS_VERSION"]}" ProcessorArchitecture="{arch}"/><Applications><Application Id="{identity["appNamePascal"]}"/><Application Id="CLI"><VisualElements AppListEntry="none"/></Application></Applications></Package>')
            package.writestr("app/resources/install-stamp.json", json.dumps(stamp))
    else:
        name = f"{artifact}-{file_version}-mac-{arch}"
        (root / f"mac-{arch}/{artifact}.app").mkdir(parents=True)
        zip_path = root / f"{name}.zip"
        with zipfile.ZipFile(zip_path, "w") as package:
            package.writestr(f"{artifact}.app/Contents/Info.plist", plistlib.dumps({"CFBundleIdentifier": identity["appId"], "CFBundleShortVersionString": version}))
            package.writestr(f"{artifact}.app/Contents/Resources/install-stamp.json", json.dumps(stamp))
        dmg_bytes = b"unsigned transport fixture"
        dmg_path = root / f"{name}.dmg"
        dmg_path.write_bytes(dmg_bytes)
        blockmap = gzip.compress(json.dumps({
            "version": "2",
            "files": [{"name": "file", "offset": 0, "checksums": ["fixture"], "sizes": [len(dmg_bytes)]}],
        }).encode("utf-8"))
        (root / f"{name}.dmg.blockmap").write_bytes(blockmap)
        (root / f"{name}.zip.blockmap").write_bytes(b"unsigned transport fixture")
        zip_bytes = zip_path.read_bytes()
        zip_sha = base64.b64encode(hashlib.sha512(zip_bytes).digest()).decode("ascii")
        dmg_sha = base64.b64encode(hashlib.sha512(dmg_bytes).digest()).decode("ascii")
        (root / f"{arch}-canary-mac.yml").write_text(hermes_yaml.safe_dump({
            "version": version or "0.0.0",
            "files": [
                {"url": zip_path.name, "sha512": zip_sha, "size": len(zip_bytes)},
                {"url": dmg_path.name, "sha512": dmg_sha, "size": len(dmg_bytes)},
            ],
            "path": zip_path.name,
            "sha512": zip_sha,
        }, sort_keys=False))


@pytest.mark.parametrize("platform", ["win32", "darwin"])
@pytest.mark.parametrize("arch", ["arm64", "x64"])
@pytest.mark.parametrize("variant,phase,commit_build", [
    ("bundled", "", False), ("bundled", "candidate", False),
    ("light", "", False), ("bundled", "", True),
])
def test_canary_metadata_is_recorded_and_receipt_bound(canary, r2_server, platform, arch, variant, phase, commit_build):
    clone, identity, original_env, run = canary
    env = {**original_env, "HERMES_DESKTOP_VARIANT": variant, "RELEASE_PHASE": phase}
    if phase == "candidate":
        env["RELEASE_TAG"] = env["HERMES_PAYLOAD_TAG"] = "v0.1.2"
        env["FIXTURE_WINDOWS_VERSION"] = "0.1.2.0"
    if commit_build:
        env["RELEASE_TAG"] = env["HERMES_PAYLOAD_TAG"] = ""
        env["HERMES_BUILD_COMMIT"] = env["RELEASE_COMMIT"]
    root = clone / "apps/desktop/release"
    native_leg(root, identity, env, platform, arch)
    script = stage_script(f"{platform}-{arch}", "commit" if commit_build else "release")
    result = run(script, **env, TARGET=f"{platform}-{arch}")
    assert result.returncode == 0, result.stdout + result.stderr
    prefix = f"releases/commit/{env['RELEASE_COMMIT']}/" if commit_build else f"releases/tag/{env['RELEASE_TAG']}/"
    receipt = json.loads(r2_server.store[prefix + handoff.receipt_name(f"{platform}-{arch}")][0])
    metadata_name = f"metadata-{'windows' if platform == 'win32' else 'macos'}-{arch}.json"
    if variant == "light" or commit_build:
        assert not any(row["path"].startswith("metadata-") for row in receipt["files"])
        return
    entry = next(row for row in receipt["files"] if row["path"] == metadata_name)
    body = r2_server.store[prefix + metadata_name][0]
    metadata = json.loads(body)
    assert entry["sha256"] == hashlib.sha256(body).hexdigest()
    assert metadata["commit"] == env["RELEASE_COMMIT"] and metadata["tag"] == env["RELEASE_TAG"]
    assert metadata["version"] == (env["FIXTURE_WINDOWS_VERSION"] if platform == "win32" else _version(env["RELEASE_TAG"]))


def stage_canary(clone, identity, env, run):
    env["HERMES_ARCHIVE_TAG"] = env["RELEASE_TAG"]
    root = clone / "apps/desktop/release"
    # Stage independent per-architecture job workspaces through the actual shell.
    import shutil
    for platform in ("darwin", "win32"):
        for arch in ("arm64", "x64"):
            if root.exists():
                shutil.rmtree(root)
            native_leg(root, identity, env, platform, arch)
            result = run(stage_script(f"{platform}-{arch}", "release"), **env, TARGET=f"{platform}-{arch}")
            assert result.returncode == 0, result.stdout + result.stderr
    bundle = root / f"{identity['artifactNamePascal']}-{env['FIXTURE_WINDOWS_VERSION']}-win.msixbundle"
    with zipfile.ZipFile(bundle, "w") as package:
        package.writestr("AppxMetadata/AppxBundleManifest.xml", f'<Bundle><Identity Name="{identity["msixAppIdWithOrg"]}" Publisher="CN=Fixture" Version="{env["FIXTURE_WINDOWS_VERSION"]}"/><Packages><Package Type="application" Architecture="arm64"/><Package Type="application" Architecture="x64"/></Packages></Bundle>')
    result = run('python -m scripts.releases.handoff stage --tag "$RELEASE_TAG" --commit "$RELEASE_COMMIT" --name windows-universal --root apps/desktop/release --include "*.msixbundle"', **env)
    assert result.returncode == 0, result.stdout + result.stderr
    jobs = hermes_yaml.safe_load((ROOT / ".github/workflows/stable-release.yml").read_text())["jobs"]
    candidate = jobs["candidate-manifest"]
    output = clone / "candidate-output"
    output.write_text("")
    result = run(next(step["run"] for step in candidate["steps"] if step.get("id") == "manifest"),
                 **{**env, "RELEASE_CLAIM_TAG": env["RELEASE_TAG"],
                    "RELEASE_CLAIM_OBJECT": env["RELEASE_TAG_OBJECT"], "GITHUB_OUTPUT": str(output),
                    "RELEASE_NEEDS": json.dumps({name: {"result": "success"} for name in candidate["needs"]})})
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    env["CANDIDATE_MANIFEST_URL"] = outputs["manifest-url"]
    env["CANDIDATE_MANIFEST_SHA256"] = outputs["manifest-sha256"]
    return bundle


def test_published_canary_workflow_advances_only_after_every_gate(canary, r2_server, monkeypatch, tmp_path):
    clone, identity, env, run = canary
    stage_canary(clone, identity, env, run)
    publisher = canary_job()
    advance = step_script(publisher, "Publish the canary and advance its channels")
    verify = step_script(publisher, "Verify the accepted packages and stage the Termux pool")
    script = verify + "\n" + advance
    before = dict(r2_server.store)
    for job in publisher["needs"]:
        for outcome in ("failure", "skipped", "cancelled", None):
            needs = json.loads(env["RELEASE_NEEDS"])
            if outcome is None:
                del needs[job]
            else:
                needs[job] = {"result": outcome}
            result = run(script, RELEASE_NEEDS=json.dumps(needs))
            assert result.returncode != 0 and job in result.stderr
            assert r2_server.store == before
    release = Path(env["FIXTURE_RELEASE"])
    published = json.loads(release.read_text())
    for bad in ({**published, "isPrerelease": False},):
        release.write_text(json.dumps(bad))
        result = run(script)
        assert result.returncode != 0 and "prerelease" in result.stderr
        assert r2_server.store == before
    release.write_text(json.dumps({**published, "isDraft": True}))
    result = run(script, RELEASE_TAG_OBJECT="b" * 40)
    assert result.returncode != 0 and "moved" in result.stderr
    assert json.loads(release.read_text())["isDraft"] is True
    assert r2_server.store == before
    release.write_text(json.dumps(published))
    prefix = f"releases/tag/{env['RELEASE_TAG']}/"
    for key in (prefix + "metadata-macos-arm64.json",
                prefix + f"{identity['artifactNamePascal']}-{artifact_version(_version(env['RELEASE_TAG']))}-mac-arm64.zip"):
        saved = r2_server.store.pop(key)
        missing = dict(r2_server.store)
        result = run(script)
        assert result.returncode != 0
        assert r2_server.store == missing
        r2_server.store[key] = (b"corrupt", '"corrupt"')
        corrupted = dict(r2_server.store)
        result = run(script)
        expected = "checksum mismatch" if "metadata-" in key else f"Channel read-back differs: {key}"
        assert result.returncode != 0 and expected in result.stderr
        assert r2_server.store == corrupted
        r2_server.store[key] = saved
    assert r2_server.store == before
    # The controller owns the draft flip and its independent custody read-back.
    release.write_text(json.dumps({**published, "isDraft": True}))
    result = run(script)
    assert result.returncode == 0, result.stdout + result.stderr
    resolved = ChannelReader(env["CLOUDFLARE_R2_PUBLIC_URL"], repository=env["GITHUB_REPOSITORY"]).resolve("canary")
    assert resolved.manifest is not None
    assert resolved.manifest["request"]["windowsVersion"] == "26.913.0.1000"
    assert resolved.manifest["request"]["commit"] == env["RELEASE_COMMIT"]
    assert len(resolved.manifest["packages"]) == 2
    assert {(row["platform"], row["arch"]) for row in resolved.manifest["packages"]} == {
        ("darwin", "arm64"), ("darwin", "x64"),
    }
    # Bootstrap reads actual receipt-bound artifacts and the promoted native feeds,
    # rather than asking canary for a stable-only candidate manifest.
    from scripts.releases import stable
    from hermes_cli.release_channels import canonical_json
    mac = resolved.manifest["packages"][0]
    mac_feed = json.loads(r2_server.store[mac["feed"]["key"]][0])
    for entry in mac_feed["files"]:
        entry["url"] = entry["url"].removeprefix(env["CLOUDFLARE_R2_PUBLIC_URL"])
    mac_feed["path"] = mac_feed["path"].removeprefix(env["CLOUDFLARE_R2_PUBLIC_URL"])
    r2_server.store["releases/darwin/canary/canary-mac.yml"] = (canonical_json(mac_feed), '"feed"')
    monkeypatch.setattr(stable, "output", lambda args: env["RELEASE_COMMIT"] if "/commits/" in args[2]
                        else json.dumps({"draft": False, "prerelease": True, "published_at": "fixture-published"}))
    assert channel_releases.verify_bootstrap(resolved.manifest["request"], resolved.manifest,
                                            env["CLOUDFLARE_R2_PUBLIC_URL"], env["GITHUB_REPOSITORY"])
    saved_feed = r2_server.store["releases/darwin/canary/canary-mac.yml"]
    bad = json.loads(saved_feed[0]); bad["version"] = "9.0.0"
    r2_server.store["releases/darwin/canary/canary-mac.yml"] = (canonical_json(bad), '"bad"')
    with pytest.raises(ValueError, match="promoted"):
        channel_releases.verify_bootstrap(resolved.manifest["request"], resolved.manifest,
                                         env["CLOUDFLARE_R2_PUBLIC_URL"], env["GITHUB_REPOSITORY"])
    r2_server.store["releases/darwin/canary/canary-mac.yml"] = saved_feed
    after = dict(r2_server.store)
    assert run(script).returncode == 0
    assert r2_server.store == after
    # A later canary really advances the existing head and native quad, rather
    # than merely succeeding at the empty-channel bootstrap case.
    newer_tag = "canary.20260913T001100Z-v0.1.2"
    _git("tag", "-a", newer_tag, "-m", _canary_claim(env["RELEASE_COMMIT"]), cwd=clone)
    newer_object = _git("rev-parse", f"{newer_tag}^{{tag}}", cwd=clone)
    _git("push", "origin", newer_tag, cwd=clone)
    newer = {**env, "RELEASE_TAG": newer_tag, "HERMES_PAYLOAD_TAG": newer_tag,
             "RELEASE_TAG_OBJECT": newer_object,
             "FIXTURE_WINDOWS_VERSION": "26.913.0.1100"}
    stage_canary(clone, identity, newer, run)
    release.write_text(json.dumps({**published, "tagName": newer_tag}))
    result = run(script, **newer)
    assert result.returncode == 0, result.stdout + result.stderr
    advanced = ChannelReader(env["CLOUDFLARE_R2_PUBLIC_URL"], repository=env["GITHUB_REPOSITORY"]).resolve("canary")
    assert advanced.manifest is not None
    assert advanced.manifest["request"]["windowsVersion"] == "26.913.0.1100"
    assert advanced.terminal["head"]["sequence"] > resolved.terminal["head"]["sequence"]
    after = dict(r2_server.store)
    release.write_text(json.dumps(published))
    result = run(script)
    assert result.returncode != 0 and "stale" in result.stderr
    assert r2_server.store == after
    # A moved published tag must not retarget the accepted release, even on retry.
    _git("commit", "--allow-empty", "-m", "new source", cwd=clone)
    _git("tag", "-f", "-a", env["RELEASE_TAG"], "-m", '{"schema":1}', cwd=clone)
    _git("push", "--force", "origin", env["RELEASE_TAG"], cwd=clone)
    result = run(script)
    assert result.returncode != 0 and "moved" in result.stderr
    assert r2_server.store == after


def test_darwin_channel_record_and_all_macos_record_steps_provision_ruamel(canary, r2_server, tmp_path):  # health: allow F811 -- pytest injects the imported r2_server fixture by parameter name
    """Every macOS ``release_artifacts record`` workflow step that can see a ``*-mac.yml`` feed
    provisions ``ruamel.yaml`` via ``scripts.ci.python_packages`` under bare bootstrap Python."""
    jobs = workflow_jobs()
    legs = native_builds(jobs)
    darwin_legs = [(target, mode, job_id) for (target, mode), job_id in legs.items() if target.startswith("darwin-")]
    assert darwin_legs

    # Structural guard: every step in desktop-bundled-release.yml that invokes macOS artifact
    # recording must be either one of the exercised native build staging steps (tag/candidate or
    # channel) or a commit-claim stager job (whose staged root rejects *-mac.yml feeds).
    covered_steps = {
        (job_id, stage_step(jobs[job_id], channel=channel).get("name", ""))
        for _target, _mode, job_id in darwin_legs
        for channel in (False, True)
    }
    covered_steps |= {(job_id, step["name"]) for _target, _mode, job_id in darwin_legs
                      for step in record_steps(jobs[job_id])}
    claim_stager_jobs = set(commit_claim_stagers(jobs).values())
    all_macos_record_steps = {
        (job_id, step.get("name", ""))
        for job_id, job in jobs.items()
        for step in job.get("steps", [])
        if "scripts.bundles.release_artifacts" in step.get("run", "")
        and "--platform macos" in step.get("run", "")
    }
    uncovered = {item for item in all_macos_record_steps if item not in covered_steps and item[0] not in claim_stager_jobs}
    assert not uncovered, f"macOS release_artifacts record step(s) missing bare-Python ruamel coverage: {sorted(uncovered)}"

    clone, _identity, original_env, run = canary
    channel_id = preview_identity("preview", "c" * 16)
    request = {
        "schema": 1, "buildId": "a" * 32, "channel": "preview", "sequence": 7,
        "repository": "NousResearch/hermes-agent", "commit": original_env["RELEASE_COMMIT"],
        "sourceVersion": "0.1.2", "version": "0.0.7", "windowsVersion": "0.0.7.0",
        "identity": channel_id, "bundleEnv": {}, "publicBase": original_env["CLOUDFLARE_R2_PUBLIC_URL"],
    }
    (tmp_path / "channel-request.json").write_text(json.dumps(request), encoding="utf-8")
    (clone / ".build/channel-controller").mkdir(parents=True, exist_ok=True)

    # Exercise each distinct darwin channel record step under the canary fixture's _BlockRuamel driver.
    seen_runs: set[str] = set()
    for target, _mode, job_id in darwin_legs:
        script = stage_step(jobs[job_id], channel=True)["run"]
        if script in seen_runs:
            continue
        seen_runs.add(script)
        arch = target.split("-", 1)[1]
        root = clone / "apps/desktop/release"
        native_leg(root, channel_id, original_env, "darwin", arch, channel_request=request)
        result = run(script, RUNNER_TEMP=str(tmp_path), TARGET=target,
                     RELEASE_TAG="", TAG="", HERMES_PAYLOAD_TAG="")
        assert result.returncode == 0, result.stdout + result.stderr
        prefix = handoff.channel_prefix(request)
        metadata_name = f"metadata-macos-{arch}.json"
        body = r2_server.store[prefix + metadata_name][0]
        metadata = json.loads(body)
        assert metadata["commit"] == request["commit"] and metadata["version"] == request["version"]
        assert metadata["filename"] == f"{channel_id['artifactNamePascal']}-{request['version']}-mac-{arch}.zip"
