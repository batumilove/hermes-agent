"""Reject Pillow extensions that retain a Homebrew codec load command."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys


FORBIDDEN_PREFIXES = ("/opt/homebrew/", "/usr/local/opt/", "/usr/local/Cellar/")
EXTENSIONS = ("_imaging", "_webp")


def _extension_paths(python: str) -> list[Path]:
    code = (
        "import importlib.util, pathlib; "
        "names = ('PIL._imaging', 'PIL._webp'); "
        "print('\\n'.join(str(pathlib.Path(importlib.util.find_spec(name).origin)) for name in names))"
    )
    result = subprocess.run([python, "-c", code], check=True, capture_output=True, text=True)
    paths = [Path(line) for line in result.stdout.splitlines() if line]
    if len(paths) != len(EXTENSIONS) or any(not path.is_file() for path in paths):
        raise RuntimeError("Pillow JPEG/WebP extension modules are not installed")
    return paths


def linked_paths(extension: Path) -> tuple[str, ...]:
    """Return the dylib paths reported by macOS's ``otool`` for *extension*."""
    try:
        result = subprocess.run(["otool", "-L", str(extension)], check=True,
                                capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"unable to inspect Pillow extension {extension}") from exc
    return tuple(line.strip().split(" ", 1)[0] for line in result.stdout.splitlines()[1:] if line.strip())


def check(python: str) -> None:
    failures: list[str] = []
    for extension in _extension_paths(python):
        for dependency in linked_paths(extension):
            if dependency.startswith(FORBIDDEN_PREFIXES) or "/Cellar/" in dependency:
                failures.append(f"{extension}: {dependency}")
    if failures:
        raise RuntimeError("Pillow extensions retain Homebrew dependencies:\n" + "\n".join(failures))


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
