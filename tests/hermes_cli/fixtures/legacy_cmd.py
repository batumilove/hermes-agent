"""Legacy Windows commands remain readable after publication became native-only."""
import base64
from pathlib import Path

from hermes_cli import _launchers


def write_cmd_launcher(bin_dir: Path, name: str, checkout: Path, python: Path) -> Path:
    script = _launchers._launcher_script(name, checkout, None)
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    code = f"import base64; exec(base64.b64decode('{encoded}'))"
    target = bin_dir / f"{name}.cmd"
    target.write_bytes(f'@echo off\r\n"{python}" -I -c "{code}" %*\r\n'.encode())
    return target
