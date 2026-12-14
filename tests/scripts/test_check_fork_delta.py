from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_fork_delta.py"
SPEC = importlib.util.spec_from_file_location("check_fork_delta", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _fixture_repo(tmp_path: Path, patterns: list[str]) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / ".github").mkdir()
    (repo / ".github" / "upstream-base").write_text(f"{base}\n", encoding="utf-8")
    manifest = {
        "version": 1,
        "upstream": {
            "repository": "example/project",
            "branch": "main",
            "base_file": ".github/upstream-base",
        },
        "patches": [
            {
                "id": "owned",
                "kind": "core",
                "rationale": "fixture",
                "paths": patterns,
                "tests": ["pytest"],
                "retirement": "when upstream is equivalent",
            }
        ],
    }
    manifest_path = repo / ".github" / "batumi-patches.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "owned.py").write_text("owned = True\n", encoding="utf-8")
    (repo / "outside.txt").write_text("outside\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fork delta")
    return repo, manifest_path


def _squash_sync_fixture(
    tmp_path: Path,
    *,
    source_matches_squash: bool = True,
) -> tuple[Path, Path, str]:
    repo = tmp_path / "squash-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "upstream.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "upstream base")
    upstream_base = _git(repo, "rev-parse", "HEAD")

    (repo / "src").mkdir()
    (repo / "src" / "owned.py").write_text("owned = True\n", encoding="utf-8")
    (repo / ".github").mkdir()
    (repo / ".github" / "upstream-base").write_text(
        f"{upstream_base}\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "reconciled source")
    source_head = _git(repo, "rev-parse", "HEAD")
    source_tree = _git(repo, "rev-parse", "HEAD^{tree}")

    _git(repo, "checkout", "--orphan", "live")
    _git(repo, "rm", "-qrf", ".")
    (repo / "fork-parent.txt").write_text("fork\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fork parent")
    fork_parent = _git(repo, "rev-parse", "HEAD")

    squash_tree = source_tree
    if not source_matches_squash:
        (repo / "tampered.txt").write_text("tampered\n", encoding="utf-8")
        _git(repo, "add", ".")
        squash_tree = _git(repo, "write-tree")
    squash_commit = _git(
        repo,
        "commit-tree",
        squash_tree,
        "-p",
        fork_parent,
        "-m",
        "squash sync",
    )
    _git(repo, "reset", "--hard", squash_commit)

    github = repo / ".github"
    github.mkdir(exist_ok=True)
    (github / "upstream-base").write_text(f"{upstream_base}\n", encoding="utf-8")
    (github / "upstream-sync-provenance.json").write_text(
        (
            "{\n"
            '  "version": 1,\n'
            f'  "upstream_base": "{upstream_base}",\n'
            f'  "source_head": "{source_head}",\n'
            f'  "squash_commit": "{squash_commit}",\n'
            '  "fetch_depth": 8\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    manifest = {
        "version": 1,
        "upstream": {
            "repository": "example/project",
            "branch": "main",
            "base_file": ".github/upstream-base",
            "provenance_file": ".github/upstream-sync-provenance.json",
        },
        "patches": [
            {
                "id": "owned",
                "kind": "operations",
                "rationale": "fixture",
                "paths": [".github/**", "src/**"],
                "tests": ["pytest"],
                "retirement": "when upstream is equivalent",
            }
        ],
    }
    manifest_path = github / "batumi-patches.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "record squash provenance")
    return repo, manifest_path, squash_commit


def _rewrite_provenance(repo: Path, **updates: str) -> None:
    path = repo / ".github" / "upstream-sync-provenance.json"
    provenance = json.loads(path.read_text(encoding="utf-8"))
    provenance.update(updates)
    path.write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")


def test_classify_paths_reports_every_matching_owner() -> None:
    owners = [
        MODULE.PatchOwner("broad", "core", ("src/**",)),
        MODULE.PatchOwner("exact", "core", ("src/example.py",)),
    ]
    report = MODULE.classify_paths(["src/example.py", "other.txt"], owners)
    assert report["broad"] == ["src/example.py"]
    assert report["exact"] == ["src/example.py"]
    assert report["unexplained"] == ["other.txt"]


def test_ownership_patterns_are_case_sensitive_and_include_the_directory_itself() -> None:
    owner = MODULE.PatchOwner("owner", "core", (".github/**", "src/*.py", "exact.txt"))
    report = MODULE.classify_paths(
        [
            ".github",
            ".github/deep/nested.md",
            ".github-other",
            "src/deep/module.py",
            "Src/shadow.py",
            "exact.txt",
            "exact.txt.bak",
        ],
        [owner],
    )
    assert report["owner"] == [
        ".github",
        ".github/deep/nested.md",
        "src/deep/module.py",
        "exact.txt",
    ]
    assert report["unexplained"] == [".github-other", "Src/shadow.py", "exact.txt.bak"]


def test_check_delta_reports_owned_and_unexplained_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["src/**", ".github/**"])
    monkeypatch.setattr(MODULE, "ROOT", repo)
    report = MODULE.check_delta(manifest, cwd=repo)
    assert "src/owned.py" in report["patches"]["owned"]
    assert report["unexplained"] == ["outside.txt"]


def test_check_delta_passes_when_all_paths_are_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["src/**", ".github/**", "outside.txt"])
    monkeypatch.setattr(MODULE, "ROOT", repo)
    report = MODULE.check_delta(manifest, cwd=repo)
    assert report["unexplained"] == []


def test_check_delta_counts_a_deleted_upstream_path_as_an_unowned_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["src/**", ".github/**"])
    _git(repo, "rm", "-q", "base.txt")
    _git(repo, "commit", "-qm", "remove an upstream file")
    monkeypatch.setattr(MODULE, "ROOT", repo)
    report = MODULE.check_delta(manifest, cwd=repo)
    assert report["unexplained"] == ["base.txt", "outside.txt"]


def test_missing_test_target_is_checked_in_selected_commit(tmp_path: Path) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["**"])
    data = yaml.safe_load(manifest.read_text())
    data["patches"][0]["tests"] = ["scripts/run_tests.sh tests/test_old.py::test_contract"]
    manifest.write_text(yaml.safe_dump(data))
    (repo / "tests").mkdir()
    (repo / "tests/test_old.py").touch()
    with pytest.raises(MODULE.DeltaError, match="owned.*tests/test_old.py"):
        MODULE.check_delta(manifest, cwd=repo)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "track the test")
    (repo / "tests/test_old.py").unlink()
    assert not MODULE.check_delta(manifest, cwd=repo)["unexplained"]


def test_upstream_review_separates_matching_and_divergent_changes(tmp_path: Path) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["**"])
    fork = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "official", "HEAD^")
    (repo / "src").mkdir()
    (repo / "src/owned.py").write_text("owned = True\n")
    (repo / "outside.txt").write_text("different\n")
    (repo / "only-official.txt").touch()
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "upstream changes")
    _git(repo, "checkout", "-q", fork)
    report = MODULE.check_delta(manifest, cwd=repo, official_tip="official")
    assert report["upstream_review"]["matching"] == ["src/owned.py"]
    assert report["upstream_review"]["divergent"] == ["outside.txt"]


def _bind_cli_repository(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    monkeypatch.setattr(MODULE, "check_delta", partial(MODULE.check_delta, cwd=repo))
    monkeypatch.setattr(
        MODULE, "resolve_contributor_base", partial(MODULE.resolve_contributor_base, cwd=repo)
    )


def test_cli_exit_codes_report_unexplained_paths_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["src/**", ".github/**"])
    _bind_cli_repository(monkeypatch, repo)

    assert MODULE.main(["--manifest", str(manifest)]) == 1
    captured = capsys.readouterr()
    assert "Unexplained paths:" in captured.err and "  outside.txt" in captured.err

    assert MODULE.main(["--manifest", str(manifest), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["unexplained"] == ["outside.txt"]
    assert report["patches"] == {
        "owned": [".github/batumi-patches.yaml", ".github/upstream-base", "src/owned.py"]
    }

    (tmp_path / "clean").mkdir()
    clean, clean_manifest = _fixture_repo(tmp_path / "clean", ["**"])
    _bind_cli_repository(monkeypatch, clean)
    assert MODULE.main(["--manifest", str(clean_manifest)]) == 0
    assert "Unexplained paths" not in capsys.readouterr().err

    assert MODULE.main(["--manifest", str(tmp_path / "missing.yaml")]) == 2
    assert "fork delta check failed" in capsys.readouterr().err


def test_cli_contributor_base_requires_the_recorded_base_in_official_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["**"])
    _bind_cli_repository(monkeypatch, repo)
    base = _git(repo, "rev-parse", "HEAD~1")

    assert MODULE.main(["--manifest", str(manifest), "--contributor-base", "--official-tip", "HEAD"]) == 0
    assert capsys.readouterr().out.split() == [base]

    empty_tree = subprocess.run(
        ["git", "mktree"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()
    unrelated = _git(repo, "commit-tree", empty_tree, "-m", "unrelated history")
    assert (
        MODULE.main(
            ["--manifest", str(manifest), "--contributor-base", "--official-tip", unrelated]
        )
        == 2
    )
    assert "fork delta check failed" in capsys.readouterr().err


def test_check_delta_handles_symlinked_repository_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["**"])
    symlink_root = tmp_path / "repo-link"
    symlink_root.symlink_to(repo, target_is_directory=True)
    monkeypatch.setattr(MODULE, "ROOT", symlink_root)
    symlink_manifest = symlink_root / manifest.relative_to(repo)

    report = MODULE.check_delta(symlink_manifest, cwd=symlink_root)

    assert report["unexplained"] == []


def test_check_delta_accepts_verified_squash_sync_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, squash_commit = _squash_sync_fixture(tmp_path)
    monkeypatch.setattr(MODULE, "ROOT", repo)

    report = MODULE.check_delta(manifest, cwd=repo)

    assert report["provenance"] == "squash-sync"
    assert report["contributor_base"] == squash_commit
    assert report["unexplained"] == []


def test_check_delta_rejects_squash_sync_tree_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, _ = _squash_sync_fixture(tmp_path, source_matches_squash=False)
    monkeypatch.setattr(MODULE, "ROOT", repo)

    with pytest.raises(MODULE.DeltaError, match="source and squash trees differ"):
        MODULE.check_delta(manifest, cwd=repo)


def test_resolve_contributor_base_uses_verified_squash_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, squash_commit = _squash_sync_fixture(tmp_path)
    monkeypatch.setattr(MODULE, "ROOT", repo)

    assert MODULE.resolve_contributor_base(manifest, cwd=repo) == squash_commit


def test_fetch_provenance_source_skips_network_when_object_is_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, _ = _squash_sync_fixture(tmp_path)
    monkeypatch.setattr(MODULE, "ROOT", repo)
    original_git = MODULE._git

    def no_fetch(*args: str, cwd: Path) -> str:
        assert args[0] != "fetch"
        return original_git(*args, cwd=cwd)

    monkeypatch.setattr(MODULE, "_git", no_fetch)

    assert MODULE.fetch_provenance_source(manifest, cwd=repo)


def test_fetch_provenance_source_cli_passes_selected_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "manifest.yaml"
    selected: list[str] = []

    def fetch(path: Path, *, head: str, cwd: Path = MODULE.ROOT) -> None:
        assert path == manifest.resolve()
        selected.append(head)

    monkeypatch.setattr(MODULE, "fetch_provenance_source", fetch)

    assert (
        MODULE.main(
            [
                "--manifest",
                str(manifest),
                "--head",
                "candidate-head",
                "--fetch-provenance-source",
            ]
        )
        == 0
    )
    assert selected == ["candidate-head"]


def test_fetch_provenance_source_skips_obsolete_proof_for_direct_ancestry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest = _fixture_repo(tmp_path, ["**"])
    raw_manifest = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    raw_manifest["upstream"]["provenance_file"] = (
        ".github/upstream-sync-provenance.json"
    )
    manifest.write_text(yaml.safe_dump(raw_manifest), encoding="utf-8")
    (repo / ".github" / "upstream-sync-provenance.json").write_text(
        json.dumps(
            {
                "version": 1,
                "upstream_base": "0" * 40,
                "source_head": "1" * 40,
                "squash_commit": "2" * 40,
                "fetch_depth": 8,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(MODULE, "ROOT", repo)
    original_git = MODULE._git

    def no_fetch(*args: str, cwd: Path) -> str:
        assert args[0] != "fetch"
        return original_git(*args, cwd=cwd)

    monkeypatch.setattr(MODULE, "_git", no_fetch)

    assert MODULE.fetch_provenance_source(manifest, cwd=repo) is None


@pytest.mark.parametrize("is_shallow", [False, True])
def test_fetch_provenance_source_uses_bounded_filtered_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_shallow: bool
) -> None:
    repo, manifest, _ = _squash_sync_fixture(tmp_path)
    monkeypatch.setattr(MODULE, "ROOT", repo)
    original_git = MODULE._git
    calls: list[tuple[str, ...]] = []
    source = json.loads(
        (repo / ".github" / "upstream-sync-provenance.json").read_text(
            encoding="utf-8"
        )
    )["source_head"]

    def missing_source(*args: str, cwd: Path) -> str:
        if args == ("rev-parse", "--is-shallow-repository"):
            return "true" if is_shallow else "false"
        if args[0] == "cat-file":
            raise MODULE.DeltaError("missing")
        if args[0] == "fetch":
            calls.append(args)
            return ""
        return original_git(*args, cwd=cwd)

    monkeypatch.setattr(MODULE, "_git", missing_source)

    MODULE.fetch_provenance_source(manifest, cwd=repo)

    assert calls == [
        (
            "fetch",
            *(("--depth=8",) if is_shallow else ()),
            "--filter=blob:none",
            "--no-tags",
            "origin",
            source,
        )
    ]


def test_check_delta_fetches_missing_provenance_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, _ = _squash_sync_fixture(tmp_path)
    monkeypatch.setattr(MODULE, "ROOT", repo)
    original_git = MODULE._git
    provenance = json.loads(
        (repo / ".github" / "upstream-sync-provenance.json").read_text(
            encoding="utf-8"
        )
    )
    source = provenance["source_head"]
    source_available = False
    fetches: list[tuple[str, ...]] = []

    def shallow_checkout(*args: str, cwd: Path) -> str:
        nonlocal source_available
        if args == ("cat-file", "-e", f"{source}^{{commit}}") and not source_available:
            raise MODULE.DeltaError("missing source")
        if args[0] == "fetch":
            fetches.append(args)
            source_available = True
            return ""
        return original_git(*args, cwd=cwd)

    monkeypatch.setattr(MODULE, "_git", shallow_checkout)

    report = MODULE.check_delta(manifest, cwd=repo)

    assert report["provenance"] == "squash-sync"
    assert report["unexplained"] == []
    assert fetches == [
        (
            "fetch",
            "--filter=blob:none",
            "--no-tags",
            "origin",
            source,
        )
    ]


def test_check_delta_rejects_source_without_recorded_upstream_ancestry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, squash_commit = _squash_sync_fixture(tmp_path)
    _rewrite_provenance(repo, source_head=squash_commit)
    monkeypatch.setattr(MODULE, "ROOT", repo)

    with pytest.raises(MODULE.DeltaError, match="upstream base is not an ancestor"):
        MODULE.check_delta(manifest, cwd=repo)


def test_check_delta_rejects_squash_commit_outside_head_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, manifest, _ = _squash_sync_fixture(tmp_path)
    source_head = json.loads(
        (repo / ".github" / "upstream-sync-provenance.json").read_text(
            encoding="utf-8"
        )
    )["source_head"]
    _rewrite_provenance(repo, squash_commit=source_head)
    monkeypatch.setattr(MODULE, "ROOT", repo)

    with pytest.raises(MODULE.DeltaError, match="squash commit is not an ancestor"):
        MODULE.check_delta(manifest, cwd=repo)


def test_manifest_rejects_duplicate_patch_ids(tmp_path: Path) -> None:
    manifest = yaml.safe_load((ROOT / ".github" / "batumi-patches.yaml").read_text())
    manifest["patches"].append(dict(manifest["patches"][0]))
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    with pytest.raises(MODULE.DeltaError, match="duplicate patch id"):
        MODULE.load_manifest(path)


def _assign(target: dict, keys: tuple[str | int, ...], value: object) -> None:
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value


@pytest.mark.parametrize(
    ("keys", "value", "message"),
    [
        (("version",), 2, "version must be 1"),
        (("patches",), [], "patches must be a non-empty list"),
        (("patches", 0, "kind"), "unclassified", "kind must be one of"),
        (("patches", 0, "tests"), [], "tests must be a non-empty string list"),
        (("patches", 0, "tests"), ["pytest", " "], "tests must be a non-empty string list"),
        (("patches", 0, "paths"), [], "paths must be a non-empty string list"),
        (("upstream", "base_file"), "../upstream-base", "base_file must stay inside the repository"),
    ],
    ids=["version", "no-patches", "kind", "empty-tests", "blank-tests", "empty-paths", "escaping-base"],
)
def test_manifest_rejects_incomplete_or_escaping_records(
    tmp_path: Path, keys: tuple[str | int, ...], value: object, message: str
) -> None:
    raw = yaml.safe_load((ROOT / ".github" / "batumi-patches.yaml").read_text(encoding="utf-8-sig"))
    _assign(raw, keys, value)
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(MODULE.DeltaError, match=message):
        MODULE.load_manifest(path)


def test_load_provenance_accepts_optional_history(tmp_path: Path) -> None:
    base = {
        "version": 1,
        "upstream_base": "a" * 40,
        "source_head": "b" * 40,
        "squash_commit": "c" * 40,
        "fetch_depth": 8,
    }
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({**base, "history": [{"pr": 275}]}), encoding="utf-8")
    values = MODULE._load_provenance(ok)
    assert values["upstream_base"] == "a" * 40

    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps(base), encoding="utf-8")
    assert MODULE._load_provenance(bare)["fetch_depth"] == 8

    bad_extra = tmp_path / "bad_extra.json"
    bad_extra.write_text(json.dumps({**base, "surprise": 1}), encoding="utf-8")
    with pytest.raises(MODULE.DeltaError, match="provenance fields must be"):
        MODULE._load_provenance(bad_extra)

    bad_history = tmp_path / "bad_history.json"
    bad_history.write_text(json.dumps({**base, "history": "not-a-list"}), encoding="utf-8")
    with pytest.raises(MODULE.DeltaError, match="history must be a list"):
        MODULE._load_provenance(bad_history)


def test_v1_relationship_also_requires_supplied_official_history(tmp_path, monkeypatch):
    repo, manifest, _ = _squash_sync_fixture(tmp_path)
    monkeypatch.setattr(MODULE, "ROOT", repo)
    with pytest.raises(MODULE.DeltaError, match="trusted official upstream"):
        MODULE.resolve_upstream_relationship(manifest, cwd=repo, official_tip="HEAD")
