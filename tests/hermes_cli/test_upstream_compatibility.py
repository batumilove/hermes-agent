"""Offline imported-release admission without changing fork identity."""
import subprocess

import pytest

from hermes_cli import plugins_manifest as manifests


@pytest.mark.parametrize("package", ["hermes_cli", "hermes_agent/hermes_cli"])
def test_receipt_root_follows_executing_install_not_profile_or_cwd(tmp_path, monkeypatch, package):
    from hermes_cli import _startup_fast, upstream_compatibility as compat

    install = tmp_path / "install"
    (install / "hermes_agent/compat").mkdir(parents=True)
    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(_startup_fast, "__file__", str(install / package / "_startup_fast.py"))
    assert compat._executing_repo() == install


def test_imported_release_admits_without_relabeling(monkeypatch, tmp_path):
    from hermes_cli import upstream_compatibility as compat
    from hermes_cli.version_info import VersionInfo

    identity = VersionInfo("0.14.0", "0.14.0+1", 1, "a" * 40, None, "git")
    monkeypatch.setattr("hermes_cli.version_info.get_version_info", lambda: identity)
    monkeypatch.setattr(compat, "verified_upstream_version", lambda: "0.22.0")
    assert manifests.requires_hermes_error({"requires_hermes": ">=0.19.0"}) is None
    assert manifests.running_hermes_version() == "0.14.0"
    assert identity.base_version == "0.14.0"


def test_unknown_identity_is_not_admitted(monkeypatch):
    monkeypatch.setattr(manifests, "running_hermes_version", lambda: "unknown")
    assert manifests.requires_hermes_error({"requires_hermes": ">=0.19.0"})


@pytest.mark.parametrize("current,spec,accepted", [
    ("0.22.0", ">=0.19", True), ("0.14.0", ">=0.19", False),
    ("0.22.0", "<0.20", False), ("0.14.0", "<0.20", True),
])
def test_ordinary_admission(monkeypatch, current, spec, accepted):
    from hermes_cli import upstream_compatibility as compat
    monkeypatch.setattr(manifests, "running_hermes_version", lambda: current)
    monkeypatch.setattr(compat, "verified_upstream_version", lambda: None)
    assert (manifests.requires_hermes_error({"requires_hermes": spec}) is None) == accepted


def test_receipt_requires_immutable_tag_object(release_repo, tmp_path_factory):
    from hermes_cli import upstream_compatibility as compat

    repo, receipt = release_repo
    assert compat.validate_receipt(repo, receipt) == receipt["release_tag"][1:]
    # Explicit revision packing retains all committed proof but not tag objects.
    missing = tmp_path_factory.mktemp("missing-tag")
    subprocess.run(["git", "init", "-q", str(missing)], check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo).strip()
    pack = subprocess.check_output(
        ["git", "pack-objects", "--stdout", "--revs"], cwd=repo, input=head + b"\n")
    subprocess.run(["git", "index-pack", "--stdin"], cwd=missing, input=pack,
                   check=True, capture_output=True)
    subprocess.run(["git", "checkout", "--detach", head.decode()], cwd=missing,
                   check=True, capture_output=True)
    absent = subprocess.run(["git", "cat-file", "-t", receipt["tag_object"]],
                            cwd=missing, capture_output=True, check=False)
    assert absent.returncode != 0
    assert (missing / compat.RECEIPT_PATH).read_bytes() == (repo / compat.RECEIPT_PATH).read_bytes()
    assert compat.validate_receipt(missing, receipt) is None
    assert compat.validate_receipt(repo, receipt) == receipt["release_tag"][1:]


def test_missing_and_malformed_receipt_are_denied(tmp_path, monkeypatch):
    from hermes_cli import upstream_compatibility as compat

    monkeypatch.setattr(compat, "_executing_repo", lambda: tmp_path)
    monkeypatch.setattr("hermes_cli.version_info._resolve_stamp_file", lambda: None)
    assert compat.verified_upstream_version() is None
    (tmp_path / ".github").mkdir()
    (tmp_path / compat.RECEIPT_PATH).write_text("{broken", encoding="utf-8")
    assert compat.verified_upstream_version() is None


def test_git_is_offline_and_read_only(monkeypatch, tmp_path):
    from hermes_cli import upstream_compatibility as compat
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "abc\n", "")
    monkeypatch.setattr(subprocess, "run", run)
    assert compat._git(tmp_path, "rev-parse", "HEAD") == "abc"
    argv, kwargs = calls[0]
    assert "fetch" not in argv
    assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
    assert kwargs["env"]["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""


def test_packaged_workspace_admits_without_contributor_scripts(tmp_path):
    """Wheels and PM-copied workspaces ship no ``scripts`` package, so admission has to
    import from the installed package."""
    import os
    import sys
    from pathlib import Path

    from pm.workspace import _copy_core_inputs

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _copy_core_inputs(Path(__file__).resolve().parents[2], workspace)
    assert not (workspace / "scripts").exists()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    # -I drops inherited Python paths: only the PM copy can supply hermes_cli.
    code = """
import importlib.util, sys
from pathlib import Path
from unittest.mock import patch
assert importlib.util.find_spec("scripts") is None
sys.path.insert(0, sys.argv[1])
from hermes_cli import plugins_manifest
assert Path(plugins_manifest.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())
with patch.object(plugins_manifest, "running_hermes_version", return_value="0.22.5"):
    print(plugins_manifest.requires_hermes_error({"requires_hermes": ">=0.21.7"}))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(workspace)], cwd=unrelated,
        env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "None"
