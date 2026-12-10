"""Install paths preserve reviewed overlay bytes and upstream provenance atomically."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hermes_cli import plugins_cmd as pc, plugins_cmd_catalog as catalog, plugins_fork_overlay as overlay
from hermes_cli.plugin_catalog import PluginCatalogEntry
from tests.hermes_cli.plugin_worker_support import (
    git,
    isolated_python as isolated_python,  # noqa: PLC0414
    plugin_world as plugin_world,  # noqa: PLC0414
)

_BEFORE = b"VALUE = 'original'\n"
_AFTER = b"VALUE = 'reviewed'\n"
_ADDED = b"READY = True\n"
_PATCH = b"""diff --git a/adapter.py b/adapter.py
--- a/adapter.py
+++ b/adapter.py
@@ -1 +1 @@
-VALUE = 'original'
+VALUE = 'reviewed'
diff --git a/webhook_security.py b/webhook_security.py
new file mode 100644
--- /dev/null
+++ b/webhook_security.py
@@ -0,0 +1 @@
+READY = True
"""


def _digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(plugin_world, monkeypatch):
    repo = plugin_world.root / "origin"
    tree = repo / "feishu"
    tree.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    (tree / "plugin.yaml").write_text("name: feishu\nversion: 2.0.1\n")
    (tree / "__init__.py").write_text("def register(ctx):\n    pass\n")
    (tree / "adapter.py").write_bytes(_BEFORE)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "official fixture")
    commit = git(repo, "rev-parse", "HEAD")
    assets = plugin_world.root / "assets"
    assets.mkdir()
    (assets / "webhook.patch").write_bytes(_PATCH)
    manifest = {
        "source_repository": overlay.SOURCE_REPOSITORY, "source_commit": commit, "source_version": "2.0.1",
        "patch": "webhook.patch", "patch_sha256": _digest(_PATCH),
        "files": {
            "adapter.py": {"input_sha256": _digest(_BEFORE), "output_sha256": _digest(_AFTER)},
            "webhook_security.py": {"input_sha256": None, "output_sha256": _digest(_ADDED)},
        },
    }
    (assets / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(overlay, "SOURCE_COMMIT", commit)
    monkeypatch.setattr(overlay, "_ASSETS", assets)
    clone = pc._clone_plugin_repo
    monkeypatch.setattr(pc, "_clone_plugin_repo", lambda dest, url, revision, subdir=None:
                        clone(dest, repo.as_uri(), revision, subdir))
    entry = PluginCatalogEntry(name="feishu", repo=overlay.SOURCE_REPOSITORY, subdir="feishu", sha=commit,
                               tier="official", description="fixture", maintainer="fixture")
    return plugin_world, repo, entry, assets


def _assert_installed(world):
    environment, _, entry, assets = world
    target = environment.home / "plugins" / "feishu"
    assert (target / "adapter.py").read_bytes() == _AFTER
    assert (target / "webhook_security.py").read_bytes() == _ADDED
    record = pc._read_install_metadata()["feishu"]
    assert record["revision"] == entry.sha
    assert record["source"] == entry.repo + "#feishu"
    assert record["catalog"]["sha"] == record["catalog"]["pin"] == entry.sha
    assert record["fork_overlay"]["source_commit"] == entry.sha
    assert record["fork_overlay"]["patch_sha256"] == _digest((assets / "webhook.patch").read_bytes())
    return target


@pytest.mark.parametrize("via_migration", [False, True])
def test_install_migration_reinstall_and_update_scan_verified_bytes(world, monkeypatch, via_migration):
    environment, _, entry, _ = world
    scans = []
    original_scan = pc._scan_merged_tree

    def scan(tree, *args, **kwargs):
        assert (tree / "adapter.py").read_bytes() == _AFTER
        assert (tree / "webhook_security.py").read_bytes() == _ADDED
        scans.append(tree)
        return original_scan(tree, *args, **kwargs)

    monkeypatch.setattr(pc, "_scan_merged_tree", scan)
    if via_migration:
        from hermes_cli import left_core_migration as migration
        (environment.home / ".env").write_text("FEISHU_APP_ID=fixture\nFEISHU_APP_SECRET=fixture\n")
        def install(name):
            catalog.install_catalog_entry(entry, force=False)
            return {"ok": True}

        placed = migration.migrate_home(environment.home,
            install=install, say=lambda line: None)
        assert "feishu" in placed
    else:
        catalog.install_catalog_entry(entry, force=False)
    target = _assert_installed(world)
    # State belongs to the profile even when the plugin has no standalone Git checkout.
    (target / "operator-state.json").write_text('{"kept":true}')
    catalog.install_catalog_entry(entry, force=True)
    _assert_installed(world)
    assert (target / "operator-state.json").read_text() == '{"kept":true}'
    from hermes_cli.plugins_transaction import update_plugin
    update_plugin(target, catalog_entry=entry,
                  carry_user_files=lambda staged: catalog._carry_user_files(target, staged, None))
    _assert_installed(world)
    assert (target / "operator-state.json").read_text() == '{"kept":true}'
    assert len(scans) == 3


def _damage_candidate(world, monkeypatch, failure):
    from dataclasses import replace
    _, repo, entry, assets = world

    def input_bytes():
        clone = pc._clone_plugin_repo

        def changed(dest, *args, **kwargs):
            sha = clone(dest, *args, **kwargs)
            (dest / "feishu" / "adapter.py").write_text("VALUE = 'changed'\n")
            return sha

        monkeypatch.setattr(pc, "_clone_plugin_repo", changed)

    def output():
        manifest = json.loads((assets / "manifest.json").read_text())
        manifest["files"]["adapter.py"]["output_sha256"] = "0" * 64
        (assets / "manifest.json").write_text(json.dumps(manifest))

    def file_set():
        manifest = json.loads((assets / "manifest.json").read_text())
        del manifest["files"]["webhook_security.py"]
        (assets / "manifest.json").write_text(json.dumps(manifest))

    def new_pin():
        (repo / "release.txt").write_text("next release\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "new upstream pin")
        return replace(entry, sha=git(repo, "rev-parse", "HEAD"))

    actions = {
        "patch": lambda: (assets / "webhook.patch").write_bytes(_PATCH + b"\n"),
        "input": input_bytes,
        "output": output,
        "missing": lambda: (assets / "manifest.json").unlink(),
        "file-set": file_set,
        "new-source": lambda: replace(entry, repo="https://example.invalid/other/plugin"),
        "new-pin": new_pin,
    }
    result = actions[failure]()
    return result if isinstance(result, PluginCatalogEntry) else entry


@pytest.mark.parametrize("operation", ["install", "update"])
@pytest.mark.parametrize("failure", ["patch", "input", "output", "missing", "file-set", "new-source", "new-pin"])
def test_integrity_refusal_keeps_old_install_and_environment(world, monkeypatch, operation, failure):
    environment, _, entry, _ = world
    catalog.install_catalog_entry(entry, force=False)
    target = _assert_installed(world)
    from pm.environments import selected_venv
    from pm.store import tree_digest
    before = tree_digest(target), pc._read_install_metadata(), selected_venv(environment.core)
    entry = _damage_candidate(world, monkeypatch, failure)

    def forbidden(*args, **kwargs):
        pytest.fail("unverified candidate reached scan or PM publication")

    monkeypatch.setattr(pc, "_scan_merged_tree", forbidden)
    import hermes_cli.plugins_transaction as transaction
    monkeypatch.setattr(transaction, "publish_plugin", forbidden)
    with pytest.raises(pc.PluginOperationError, match="fork overlay verification failed"):
        if operation == "install":
            catalog.install_catalog_entry(entry, force=True)
        else:
            transaction.update_plugin(target, catalog_entry=entry)
    assert (tree_digest(target), pc._read_install_metadata(), selected_venv(environment.core)) == before


def test_same_pin_update_repairs_legacy_install_before_disabled_tree_reuse(world, monkeypatch):
    from hermes_cli.plugins_cmd_install import _catalog_install_on_disk

    _, _, entry, _ = world
    catalog.install_catalog_entry(entry, force=False)
    target = _assert_installed(world)
    # A profile that installed the official plugin before the fork overlay existed.
    (target / "adapter.py").write_bytes(_BEFORE)
    (target / "webhook_security.py").unlink()
    metadata = pc._read_install_metadata()
    del metadata["feishu"]["fork_overlay"]
    pc._write_install_metadata(metadata)
    monkeypatch.setattr(catalog, "get_live_catalog_entry", lambda name: entry)
    assert _catalog_install_on_disk("feishu", None) is None
    sidecar = catalog.read_catalog_sidecar(target)
    assert catalog.at_catalog_pin(sidecar, entry.sha)

    result = catalog.repin_catalog_plugin(target, sidecar)

    assert result.changed
    _assert_installed(world)
    assert _catalog_install_on_disk("feishu", None)[0] == target
