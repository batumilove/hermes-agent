"""Stage static JPEG and WebP archives for portable macOS Pillow builds.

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
from pathlib import Path
import shutil
import subprocess


JPEG_HEADERS = ("jconfig.h", "jerror.h", "jmorecfg.h", "jpeglib.h", "turbojpeg.h")
JPEG_ARCHIVES = ("libjpeg.a",)
WEBP_ARCHIVES = ("libwebp.a", "libwebpdemux.a", "libwebpmux.a")
WEBP_SUPPORT_ARCHIVE = "libsharpyuv.a"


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


def _copy_file(source: Path, destination: Path) -> None:
    if not source.is_file() or source.is_symlink():
        raise RuntimeError(f"required static Pillow codec input is missing: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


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


def stage(*, jpeg_prefix: Path, webp_prefix: Path, out: Path) -> Path:
    """Copy codec headers and static archives into *out* and return its path."""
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
    try:
        subprocess.run(
            ["libtool", "-static", "-o", str(combined), str(lib / "libwebp.a"), str(lib / WEBP_SUPPORT_ARCHIVE)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("unable to combine static WebP codec archives") from exc
    combined.replace(lib / "libwebp.a")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    stage(jpeg_prefix=brew_prefix("jpeg-turbo"), webp_prefix=brew_prefix("webp"), out=args.out)
    print(args.out)


if __name__ == "__main__":
    main()
