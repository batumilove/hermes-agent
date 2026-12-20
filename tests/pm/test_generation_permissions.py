"""A generation built under umask 0002 must not stay group- or world-writable.

The VM's user manager runs services with umask 0002, so uv creates generation
directories 0775 and installed files 0664. The launcher refuses a loaded package
tree with write bits for group/other; normalising the finished build keeps the
result independent of the caller's umask.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import sys

import pytest

from tests.pm._fixtures import _run, _wheel


@pytest.mark.platforms("posix")
def test_clear_group_write_strips_write_bits_and_leaves_symlinks_alone(tmp_path):
    from pm.filesystem import clear_group_write

    root = tmp_path / "generation"
    package = root / "site-packages" / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "target").write_text("", encoding="utf-8")
    (root / "site-packages").chmod(0o775)
    package.chmod(0o775)
    (package / "__init__.py").chmod(0o664)
    (root / "private").mkdir()
    (root / "private").chmod(0o700)
    root.chmod(0o775)
    outside.chmod(0o775)
    (outside / "target").chmod(0o664)
    (root / "linked").symlink_to(outside, target_is_directory=True)

    clear_group_write(root)

    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "site-packages").stat().st_mode) == 0o755
    assert stat.S_IMODE(package.stat().st_mode) == 0o755
    assert stat.S_IMODE((package / "__init__.py").stat().st_mode) == 0o644
    assert stat.S_IMODE((root / "private").stat().st_mode) == 0o700
    # The symlink's target is outside the build and must keep its mode.
    assert stat.S_IMODE(outside.stat().st_mode) == 0o775
    assert stat.S_IMODE((outside / "target").stat().st_mode) == 0o664


@pytest.fixture
def locked_project(tmp_path):
    uv = shutil.which("uv")
    assert uv, "environment construction tests require uv on PATH"
    source = tmp_path / "source"
    source.mkdir()
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    _wheel(wheels, "base_dep")
    _wheel(wheels, "member_dep")
    (source / "pyproject.toml").write_text(
        '[project]\nname="permission-root"\nversion="1"\nrequires-python=">=3.11"\n'
        'dependencies=["base-dep==1.0"]\n'
        '[tool.uv]\npackage=false\nno-index=true\n'
        f'find-links=[{json.dumps(wheels.as_posix())}]\n'
        '[tool.uv.workspace]\nmembers=["member"]\n', encoding="utf-8",
    )
    member = source / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(
        '[project]\nname="plugin-member"\nversion="1"\nrequires-python=">=3.11"\n'
        'dependencies=["member-dep==1.0"]\n[tool.uv]\npackage=false\n', encoding="utf-8",
    )
    home = tmp_path / "isolated-home"
    home.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("UV_", "PYTHON")) and key != "VIRTUAL_ENV"}
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(home / ".hermes"),
               XDG_CONFIG_HOME=str(config), XDG_CONFIG_DIRS=str(config),
               UV_CACHE_DIR=str(tmp_path / "cache"), UV_PYTHON=sys.executable, UV_OFFLINE="1")
    _run([uv, "lock", "--python", sys.executable], cwd=source, env=env)
    return source, Path(uv), env


def _assert_tree_has_no_write_bits_for_others(paths):
    for path in paths:
        assert path.exists(), path
        mode = stat.S_IMODE(path.stat().st_mode)
        assert not mode & 0o022, f"{path} is group/other writable: {mode:o}"


@pytest.mark.platforms("posix")
def test_build_environment_normalises_modes_under_umask_0002(locked_project, tmp_path, monkeypatch):
    from pm import build_environment
    from pm.environments import site_packages

    source, uv, env = locked_project
    monkeypatch.setattr("pm._uv._toolchain", lambda **kwargs: (uv, Path(sys.executable)))
    out = tmp_path / "built environment"
    previous = os.umask(0o002)
    try:
        executable = build_environment(
            explicit=True, source=source, python=Path(sys.executable), out=out,
            cache=tmp_path / "cache", env=env, offline=True,
        )
    finally:
        os.umask(previous)

    site = site_packages(executable.parent.parent)
    _assert_tree_has_no_write_bits_for_others([
        out, site, site / "base_dep", site / "base_dep" / "__init__.py",
    ])
    assert stat.S_IMODE(site.stat().st_mode) & 0o500 == 0o500


@pytest.mark.platforms("posix")
def test_venv_apply_normalises_the_generation_tree_under_umask_0002(
    locked_project, tmp_path, monkeypatch,
):
    from pm.environments import site_packages
    from pm.packages import Venv
    import pm.paths

    source, uv, env = locked_project
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "isolated-home")
    monkeypatch.setenv("HERMES_HOME", env["HERMES_HOME"])
    monkeypatch.setattr(pm.paths, "repo_root", lambda: source)
    monkeypatch.setattr("pm._uv._toolchain", lambda **kwargs: (uv, Path(sys.executable)))

    previous = os.umask(0o002)
    try:
        prepared = Venv().apply([], plugin_dirs=[source / "member"])
    finally:
        os.umask(previous)

    generation = prepared["environment"].parent
    site = site_packages(prepared["environment"])
    _assert_tree_has_no_write_bits_for_others([
        generation,
        generation / "workspace",
        generation / ".lease-managed",
        site,
        site / "member_dep",
        site / "member_dep" / "__init__.py",
    ])
