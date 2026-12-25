"""Stage static Pillow codec archives for portable macOS builds.

Homebrew's shared libraries are convenient build inputs, but a Pillow extension
linked to them carries the formula prefix in its load commands.  Desktop and
clean-platform installs must run without Homebrew, so macOS dependency setup
copies the formula's static archives and headers into a job-owned directory and
puts that directory first in Pillow's search path.

The cache recipe is versioned in ``.github/actions/setup-pm/action.yml``. Bump
that cache namespace when this staging layout or the pinned Pillow build inputs
change, since uv cannot hash these environment variables.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from pathlib import Path
import shutil
import subprocess


JPEG_HEADERS = ("jconfig.h", "jerror.h", "jmorecfg.h", "jpeglib.h", "turbojpeg.h")
JPEG_ARCHIVES = ("libjpeg.a",)
WEBP_ARCHIVES = ("libwebp.a", "libwebpdemux.a", "libwebpmux.a")
WEBP_SUPPORT_ARCHIVE = "libsharpyuv.a"
# Homebrew ships a static libtiff archive. Pillow's AVIF support is supplied by
# the bundled pillow-heif dependency, while Homebrew's libavif bottle is shared
# only, so the native Pillow AVIF probe stays disabled in the macOS recipe.
OPTIONAL_FORMULAS = ("libtiff",)


def brew_prefix(formula: str) -> Path:
    """Return the installed Homebrew prefix for *formula*."""
    try:
        result = subprocess.run(
            ["brew", "--prefix", formula],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"unable to resolve Homebrew prefix for {formula}") from exc
    prefix = Path(result.stdout.strip())
    if not prefix.is_dir():
        raise RuntimeError(f"Homebrew prefix for {formula} is not a directory: {prefix}")
    return prefix


def brew_dependencies(formula: str) -> tuple[str, ...]:
    """Return runtime Homebrew formula dependencies for *formula*."""
    try:
        result = subprocess.run(
            ["brew", "deps", formula],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"unable to resolve Homebrew dependencies for {formula}") from exc
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


def portable_dependency_prefixes(formulas: Sequence[str] = OPTIONAL_FORMULAS) -> dict[str, Path]:
    """Resolve optional codec formulas and their transitive runtime dependencies."""
    names = set(formulas)
    pending = list(formulas)
    while pending:
        formula = pending.pop()
        for dependency in brew_dependencies(formula):
            if dependency not in names:
                names.add(dependency)
                pending.append(dependency)
    return {formula: brew_prefix(formula) for formula in sorted(names)}


def _copy_file(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise RuntimeError(f"required static Pillow codec input is missing: {source}")
    if destination.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source.resolve(), destination)


def _copy_tree(source: Path, destination: Path) -> None:
    if not source.is_dir() or source.is_symlink():
        raise RuntimeError(f"required static Pillow codec input is missing: {source}")
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            _copy_file(path, target)


def _copy_static_archives(prefixes: Mapping[str, Path], destination: Path) -> dict[str, list[Path]]:
    """Copy every static archive from formula prefixes, grouped by formula."""
    archives: dict[str, list[Path]] = {}
    for formula, prefix in prefixes.items():
        formula_archives = []
        for archive in sorted((prefix / "lib").glob("*.a")):
            target = destination / archive.name
            _copy_file(archive, target)
            formula_archives.append(target)
        archives[formula] = formula_archives
    return archives


def _combine_archives(output: Path, archives: Sequence[Path], label: str) -> None:
    """Create one static archive containing a codec and all its transitive inputs."""
    if not archives:
        raise RuntimeError(f"required static Pillow codec input is missing: {label}")
    combined = output.with_name(output.name + ".combined")
    try:
        subprocess.run(
            ["libtool", "-static", "-o", str(combined), *(str(archive) for archive in archives)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=300,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"unable to combine static {label} codec archives") from exc
    combined.replace(output)


def stage(*, jpeg_prefix: Path, webp_prefix: Path, out: Path,
          optional_prefixes: Mapping[str, Path] | None = None) -> Path:
    """Copy codec headers and static archives into *out* and return its path.

    ``optional_prefixes`` carries libtiff and its runtime dependencies. Their
    archives are merged so Pillow's ``-ltiff`` link flag does not leave a
    Homebrew dylib dependency in the extension.
    """
    if out.exists():
        if out.is_symlink() or not out.is_dir():
            raise RuntimeError(f"Pillow codec staging path is not a directory: {out}")
        shutil.rmtree(out)
    include = out / "include"
    lib = out / "lib"

    for header in JPEG_HEADERS:
        _copy_file(jpeg_prefix / "include" / header, include / header)
    _copy_tree(webp_prefix / "include" / "webp", include / "webp")
    for archive in JPEG_ARCHIVES:
        _copy_file(jpeg_prefix / "lib" / archive, lib / archive)
    for archive in WEBP_ARCHIVES:
        _copy_file(webp_prefix / "lib" / archive, lib / archive)
    support = webp_prefix / "lib" / WEBP_SUPPORT_ARCHIVE
    _copy_file(support, lib / WEBP_SUPPORT_ARCHIVE)
    # Pillow asks the linker for libwebp, libwebpmux and libwebpdemux. Merge
    # libsharpyuv into libwebp so those package-owned link flags resolve the
    # static dependency without adding a global -lsharpyuv to every extension.
    combined = lib / "libwebp-combined.a"
    _combine_archives(combined, [lib / "libwebp.a", lib / WEBP_SUPPORT_ARCHIVE], "WebP")
    combined.replace(lib / "libwebp.a")
    if optional_prefixes:
        for prefix in optional_prefixes.values():
            headers = prefix / "include"
            if headers.is_dir():
                _copy_tree(headers, include)
        archives = _copy_static_archives(optional_prefixes, lib)
        for formula in OPTIONAL_FORMULAS:
            direct_name = f"{formula}.a"
            direct = [archive for archive in archives.get(formula, []) if archive.name == direct_name]
            if not direct:
                raise RuntimeError(f"required static Pillow codec input is missing: lib/{direct_name}")
            transitive = [
                archive
                for owner, values in archives.items()
                if owner == formula or owner not in OPTIONAL_FORMULAS
                for archive in values
            ]
            _combine_archives(lib / direct_name, [*direct, *(archive for archive in transitive if archive not in direct)], formula)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--with-optional", action="store_true",
                        help="also stage libtiff and its runtime dependencies")
    args = parser.parse_args()
    optional = portable_dependency_prefixes() if args.with_optional else None
    stage(jpeg_prefix=brew_prefix("jpeg-turbo"), webp_prefix=brew_prefix("webp"), out=args.out,
          optional_prefixes=optional)
    print(args.out)


if __name__ == "__main__":
    main()
