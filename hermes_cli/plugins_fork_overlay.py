"""Verified fork overlay for the official Feishu catalog plugin.

The upstream checkout remains the source of record. Overlay provenance belongs on
the installer-owned metadata row, separately from catalog provenance.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugin_catalog import PluginCatalogEntry

SOURCE_COMMIT = "a2cd37a61a887b9f82125be046bb7e096e349610"
SOURCE_REPOSITORY = "https://github.com/NousResearch/hermes-official-plugins"
_ASSETS = Path(__file__).parent / "assets" / "feishu-webhook"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise ValueError("invalid overlay path")
    return path


def _read_bundle() -> tuple[dict, bytes, str]:
    raw = (_ASSETS / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if (manifest["source_commit"] != SOURCE_COMMIT
            or manifest["source_repository"] != SOURCE_REPOSITORY
            or manifest["source_version"] != "2.0.1"):
        raise ValueError("overlay source does not match the reviewed source")
    patch = (_ASSETS / _relative_path(manifest["patch"])).read_bytes()
    if hashlib.sha256(patch).hexdigest() != manifest["patch_sha256"]:
        raise ValueError("overlay patch SHA-256 mismatch")
    if not isinstance(manifest["files"], dict) or not manifest["files"]:
        raise ValueError("overlay has no reviewed files")
    for name, checks in manifest["files"].items():
        _relative_path(name)
        for key in ("input_sha256", "output_sha256"):
            digest = checks[key]
            if not (key == "input_sha256" and digest is None) and not (
                    isinstance(digest, str) and _SHA256.fullmatch(digest)):
                raise ValueError("invalid overlay file SHA-256")
    return manifest, patch, hashlib.sha256(raw).hexdigest()


def _verify_files(tree: Path, files: dict, key: str) -> None:
    for name, checks in files.items():
        relative = _relative_path(name)
        path = tree.joinpath(*relative.parts)
        if any(tree.joinpath(*relative.parts[:depth]).is_symlink()
               for depth in range(len(relative.parts) + 1)):
            raise ValueError(f"overlay file is linked: {name}")
        expected = checks[key]
        if expected is None:
            if path.exists():
                raise ValueError(f"overlay input already exists: {name}")
        elif not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"overlay {key} mismatch: {name}")


def _apply_verified_patch(tree: Path, manifest: dict, patch: bytes) -> None:
    from hermes_cli import plugins_cmd as pc
    from hermes_cli._subprocess_compat import noninteractive_git_env, windows_hide_flags

    git = pc._resolve_git_executable()
    if not git:
        raise ValueError("git is unavailable for the reviewed overlay")
    # An independent directory avoids ancestor-repository path interpretation and
    # confines git to copies of the reviewed inputs, including on sealed installs.
    with tempfile.TemporaryDirectory(prefix="hermes-feishu-overlay-") as directory:
        scratch = Path(directory)
        for name, checks in manifest["files"].items():
            if checks["input_sha256"] is not None:
                destination = scratch / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tree / name, destination)
        def run_patch(*args: str):
            return subprocess.run([git, "apply", *args, "-"], input=patch, cwd=scratch,
                                  env=noninteractive_git_env(), capture_output=True, timeout=30,
                                  check=False, creationflags=windows_hide_flags())

        stats = run_patch("--numstat", "-z")
        paths = [row.split(b"\t", 2)[-1].decode("utf-8") for row in stats.stdout.split(b"\0") if row]
        if stats.returncode or len(paths) != len(set(paths)) or set(paths) != set(manifest["files"]):
            raise ValueError("overlay patch paths differ from the reviewed file allowlist")
        result = run_patch("--no-index")
        if result.returncode:
            raise ValueError("reviewed overlay could not be applied")
        outputs = {path.relative_to(scratch).as_posix() for path in scratch.rglob("*")
                   if path.is_symlink() or not path.is_dir()}
        if outputs != set(manifest["files"]):
            raise ValueError("overlay output paths differ from the reviewed file allowlist")
        _verify_files(scratch, manifest["files"], "output_sha256")
        for name in manifest["files"]:
            destination = tree / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(scratch / name, destination)


def _provenance(manifest: dict, manifest_digest: str) -> dict:
    return {"name": "feishu-webhook", "source_commit": SOURCE_COMMIT,
            "manifest_sha256": manifest_digest, "patch_sha256": manifest["patch_sha256"],
            "files": manifest["files"]}


def needs_fork_overlay(tree: Path, entry: PluginCatalogEntry, record: dict) -> bool:
    """An unchanged upstream pin can still owe the fork overlay or need its bytes repaired."""
    from hermes_cli.plugin_catalog import _normalize_repo

    if entry.name != "feishu" and not record.get("fork_overlay"):
        return False
    try:
        if (entry.sha != SOURCE_COMMIT or entry.tier != "official" or entry.subdir != "feishu"
                or _normalize_repo(entry.repo) != _normalize_repo(SOURCE_REPOSITORY)):
            return True
        manifest, _, digest = _read_bundle()
        _verify_files(tree, manifest["files"], "output_sha256")
        return record.get("fork_overlay") != _provenance(manifest, digest)
    except (OSError, ValueError, KeyError, TypeError):
        return True


def apply_fork_overlay(tree: Path, *, source: str, revision: str, catalog: dict | None,
                       prior: dict | None = None) -> dict:
    """Apply the reviewed overlay and return its installer-owned metadata fields."""
    from hermes_cli import plugins_cmd as pc
    from hermes_cli.plugin_catalog import _normalize_repo

    official_source = _normalize_repo(source) == _normalize_repo(SOURCE_REPOSITORY)
    needed = (catalog or {}).get("name") == "feishu" or bool((prior or {}).get("fork_overlay"))
    needed = needed or (official_source and source.split("#", 1)[-1] == "feishu")
    if not needed:
        return {}
    try:
        if not (catalog and catalog.get("name") == "feishu" and catalog.get("tier") == "official"
                and _normalize_repo(catalog.get("repo", "")) == _normalize_repo(SOURCE_REPOSITORY)
                and catalog.get("pin") == SOURCE_COMMIT and revision == SOURCE_COMMIT
                and official_source and source.endswith("#feishu")):
            raise ValueError("Feishu requires the reviewed official catalog source and pin; update Hermes before changing it")
        manifest, patch, manifest_digest = _read_bundle()
        _verify_files(tree, manifest["files"], "input_sha256")
        _apply_verified_patch(tree, manifest, patch)
        _verify_files(tree, manifest["files"], "output_sha256")
        return {"fork_overlay": _provenance(manifest, manifest_digest)}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise pc.PluginOperationError(f"Feishu fork overlay verification failed: {exc}. "
                                      "The installed plugin is unchanged.") from exc
