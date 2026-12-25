"""Reject Pillow extensions that retain non-portable macOS load commands."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys


PORTABLE_PREFIXES = ("/usr/lib/", "/System/", "@rpath/", "@loader_path/", "@executable_path/")
REQUIRED_EXTENSIONS = {"_imaging", "_webp"}


def _extension_paths(python: str) -> list[Path]:
    code = (
        "import pathlib, PIL; "
        "print('\\n'.join(str(path) for path in sorted(pathlib.Path(PIL.__file__).parent.glob('*.so'))))"
    )
    try:
        result = subprocess.run([python, "-c", code], check=True, capture_output=True, text=True, encoding="utf-8",
                                stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("unable to locate Pillow extension modules") from exc
    paths = [Path(line) for line in result.stdout.splitlines() if line]
    names = {path.stem.split(".", 1)[0] for path in paths}
    if not REQUIRED_EXTENSIONS <= names or any(not path.is_file() for path in paths):
        raise RuntimeError("Pillow JPEG/WebP extension modules are not installed")
    return paths


def linked_paths(extension: Path) -> tuple[str, ...]:
    """Return the dylib paths reported by macOS's ``otool`` for *extension*."""
    try:
        result = subprocess.run(["otool", "-L", str(extension)], check=True,
                                capture_output=True, text=True, encoding="utf-8",
                                stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"unable to inspect Pillow extension {extension}") from exc
    return tuple(line.strip().split(" ", 1)[0] for line in result.stdout.splitlines()[1:] if line.strip())


def check(python: str) -> None:
    failures: list[str] = []
    for extension in _extension_paths(python):
        for dependency in linked_paths(extension):
            if not dependency.startswith(PORTABLE_PREFIXES):
                failures.append(f"{extension}: {dependency}")
    if failures:
        raise RuntimeError("Pillow extensions retain non-portable dependencies:\n" + "\n".join(failures))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("python", help="Python interpreter containing the installed Pillow")
    args = parser.parse_args()
    check(args.python)
    print("Pillow macOS codec load commands are portable")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
