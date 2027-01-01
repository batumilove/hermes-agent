"""Independent core/optional dependency and reviewed CVE policies."""
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_test_dependencies_are_group_only_in_manifest_and_lock():
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    hermes = next(package for package in lock["package"] if package["name"] == manifest["project"]["name"])
    assert manifest["tool"]["uv"]["default-groups"] == []
    assert "dev" in manifest["dependency-groups"]
    assert "dev" not in manifest["project"]["optional-dependencies"]
    assert "dev" in hermes["dev-dependencies"]
    assert "dev" not in hermes.get("optional-dependencies", {})


def test_core_and_optional_speech_dependencies():
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    core = {Requirement(dep).name for dep in project["dependencies"]}
    assert "packaging" in core  # Runtime code imports it directly, not transitively.
    assert "faster-whisper" not in core
    assert "faster-whisper" in {
        Requirement(dep).name for dep in project["optional-dependencies"]["whisper"]
    }


def test_starlette_server_pins_and_lock_exclude_cve_2026_48710():
    # BadHost's reviewed fixed boundary is independent of today's exact pin.
    floor = Version("1.0.1")
    metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    found = set()
    for extra, specs in metadata["project"]["optional-dependencies"].items():
        for requirement in map(Requirement, specs):
            if requirement.name != "starlette":
                continue
            pins = list(requirement.specifier)
            assert len(pins) == 1 and pins[0].operator == "==", (extra, requirement)
            assert Version(pins[0].version) >= floor, (extra, requirement)
            found.add(extra)
    assert {"web", "mcp", "computer-use"} <= found
    dev = [req for req in map(Requirement, metadata["dependency-groups"]["dev"])
           if req.name == "starlette"]
    assert len(dev) == 1
    pins = list(dev[0].specifier)
    assert len(pins) == 1 and pins[0].operator == "==" and Version(pins[0].version) >= floor
    versions = [Version(row["version"]) for row in lock["package"] if row["name"] == "starlette"]
    assert versions and all(version >= floor for version in versions)


CA_TRUST_PACKAGES = {"certifi"}
# Temporary quarantine exemptions for reviewed releases inside the 3-day window.
# Each entry maps package -> (reviewed_version, fixed_utc_cutoff_rfc3339).
# Pinning a fixed cutoff right after the reviewed upload-time (never `false`)
# ensures uv rejects any newer release until the exemption is removed.
# Remove each entry once its release is >= 3 days old.
TEMPORARY_RELEASE_AGE_EXEMPTIONS: dict[str, tuple[str, str]] = {}


def test_every_dependency_is_held_to_one_three_day_release_age():
    """Hermes's deps must be >= 3 days old when locked, exact pins included (Teknium ruling).

    A per-package exemption or date would quietly let a fresh release into the lock; the
    check runs at lock time only, so users never need a mirror that serves upload times.
    The permanent exception is CA trust stores: a CA revocation must ship the day it is released.
    Temporary exemptions for reviewed releases are pinned to an exact version and a fixed UTC
    cutoff right after that upload, so no subsequent release can bypass the 3-day window.
    """
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    uv = manifest["tool"]["uv"]
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert uv["exclude-newer"] == "3 days"
    exempt = uv.get("exclude-newer-package", {})
    assert set(exempt) <= (CA_TRUST_PACKAGES | set(TEMPORARY_RELEASE_AGE_EXEMPTIONS)), exempt
    for pkg, value in exempt.items():
        if pkg in CA_TRUST_PACKAGES:
            assert value is False, (pkg, value)
        else:
            approved_version, expected_cutoff = TEMPORARY_RELEASE_AGE_EXEMPTIONS[pkg]
            assert value == expected_cutoff, (pkg, value, expected_cutoff)
            locked_versions = [row["version"] for row in lock["package"] if row["name"] == pkg]
            assert locked_versions == [approved_version], (pkg, locked_versions, approved_version)
    assert lock["options"].get("exclude-newer-span") == "P3D"
    assert lock["options"].get("exclude-newer-package", {}) == exempt


def test_messaging_decoder_excludes_pysec_2026_4323():
    """The advisory's fixed boundary remains valid after future pin updates."""
    floor = Version("1.2.1.0")
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    specs = [req for req in map(Requirement, manifest["project"]["optional-dependencies"]["messaging"])
             if req.name == "brotlicffi"]
    assert specs
    for req in specs:
        pins = list(req.specifier)
        assert len(pins) == 1 and pins[0].operator == "=="
        assert Version(pins[0].version) >= floor
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = [Version(row["version"]) for row in lock["package"] if row["name"] == "brotlicffi"]
    assert versions and all(version >= floor for version in versions)


def test_httpx2_pins_and_lock_exclude_ghsa_7mj9_2mp8_4m2p_family():
    # 2.12.0 is the first httpx2/httpcore2 release clear of GHSA-7mj9-2mp8-4m2p,
    # GHSA-f2fp-rgf2-35cp, GHSA-h4x7-gw46-3wm6, GHSA-pf96-p4fj-6566 and
    # GHSA-8xx6-hgc6-gc2m; the boundary is independent of today's exact pin.
    floor = Version("2.12.0")
    metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    declared = dict(metadata["project"]["optional-dependencies"])
    declared["group:dev"] = metadata["dependency-groups"]["dev"]
    found = set()
    for where, specs in declared.items():
        for requirement in map(Requirement, specs):
            if requirement.name != "httpx2":
                continue
            pins = list(requirement.specifier)
            assert len(pins) == 1 and pins[0].operator == "==", (where, requirement)
            assert Version(pins[0].version) >= floor, (where, requirement)
            found.add(where)
    assert {"mcp", "computer-use", "group:dev"} <= found
    for name in ("httpx2", "httpcore2"):
        versions = [Version(row["version"]) for row in lock["package"] if row["name"] == name]
        assert versions and all(version >= floor for version in versions), (name, versions)


def test_build_and_lock_helpers_exclude_reviewed_advisories():
    """Fixed boundaries for filelock permissions and setuptools archive handling."""
    floors = {"filelock": Version("4.3.0"), "setuptools": Version("84.1.0")}
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    for name, floor in floors.items():
        versions = [Version(row["version"]) for row in lock["package"] if row["name"] == name]
        assert versions and all(version >= floor for version in versions), (name, versions)
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(spec) for spec in manifest["build-system"]["requires"]]
    setuptools = next(req for req in requirements if req.name == "setuptools")
    pins = list(setuptools.specifier)
    assert len(pins) == 1 and pins[0].operator == "=="
    assert Version(pins[0].version) >= floors["setuptools"]


def test_document_reader_pin_and_lock_include_the_pypdf_fix():
    """GHSA-vxwm-8m4v-3m2w was fixed in pypdf 7.2.0."""
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    documents = manifest["project"]["optional-dependencies"]["documents"]
    (reader,) = (req for req in map(Requirement, documents) if req.name == "pypdf")
    (pin,) = reader.specifier
    assert pin.operator == "==" and Version(pin.version) >= Version("7.2.0")
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert {p["version"] for p in lock["package"] if p["name"] == "pypdf"} == {pin.version}


def test_pillow_lock_is_pinned_to_the_reviewed_advisory_fix():
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    pillow = [row for row in lock["package"] if row["name"] == "pillow"]
    assert len(pillow) == 1
    assert pillow[0]["version"] == "13.1.0.dev0"
    assert pillow[0]["source"]["git"] == (
        "https://github.com/python-pillow/Pillow.git?rev="
        "f1d7ae17507a9131ee5f7599dd045a6ef4d40e08#"
        "f1d7ae17507a9131ee5f7599dd045a6ef4d40e08"
    )


def test_nix_overlay_supplies_pillow_build_backend():
    nix_python = (REPO_ROOT / "nix/python.nix").read_text(encoding="utf-8")
    start_marker = "      pillow = prev.pillow.overrideAttrs"
    end_marker = "      # [kittentts]"
    _before, start, remainder = nix_python.partition(start_marker)
    pillow_block, end, _after = remainder.partition(end_marker)
    assert start and end
    assert "setuptools = [ ];" in pillow_block
    assert "pybind11 = [ ];" in pillow_block
    assert "pkgs.pkg-config" in pillow_block
    assert "pkgs.libjpeg_turbo" in pillow_block
    assert "pkgs.libwebp" in pillow_block
    assert "pkgs.zlib" in pillow_block


def test_tornado_constraint_and_lock_exclude_reviewed_advisories():
    """Include the follow-up fix for GHSA-5cjw-f85j-cv6r."""
    floor = Version("6.6.1")
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(spec) for spec in manifest["tool"]["uv"]["constraint-dependencies"]]
    requirement = next(req for req in requirements if req.name == "tornado")
    assert floor in requirement.specifier
    assert Version("6.6") not in requirement.specifier
    assert Version("7") not in requirement.specifier
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = [Version(row["version"]) for row in lock["package"] if row["name"] == "tornado"]
    assert versions and all(version >= floor and version in requirement.specifier for version in versions)


def test_core_multipart_range_and_lock_exclude_releases_with_known_advisories():
    # 0.0.31 is the first python-multipart release clear of GHSA-5rvq-cxj2-64vf and
    # GHSA-v9pg-7xvm-68hf. The core range must refuse older releases by itself, without
    # relying on today's lock or on the exact pin in the `web` extra.
    metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    core = [req for req in map(Requirement, metadata["project"]["dependencies"])
            if req.name == "python-multipart"]
    assert len(core) == 1
    assert "0.0.30" not in core[0].specifier
    versions = [row["version"] for row in lock["package"] if row["name"] == "python-multipart"]
    assert versions and all(version in core[0].specifier for version in versions)
