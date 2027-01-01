"""The side-environment setup blocks shipped in the document skills, run as written.

Each block picks ``$PY`` for the helper scripts: Hermes's PM environment when ``hermes`` is on
PATH, otherwise a venv it builds and publishes under ``$HOME/.cache`` (a Docker sandbox has no
Hermes). The blocks run in Bash or PowerShell against stub interpreters, so these tests need no
network and no real pip.
"""
from pathlib import Path
import os
import shlex
import shutil
import subprocess
import sys
import textwrap

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOLS = ("bash", "mkdir", "mktemp", "readlink", "ln", "rm", "chmod", "cat")
BLOCKS = [  # (document, the venv name its sandbox branch publishes under $HOME/.cache)
    ("skills/productivity/microsoft-office/SKILL.md", "hermes-docs-venv"),
    ("skills/productivity/pdf/SKILL.md", "hermes-docs-venv"),
    ("optional-skills/finance/excel-author/SKILL.md", "hermes-docs-venv"),
    ("optional-skills/finance/pptx-author/SKILL.md", "hermes-docs-venv"),
    ("skills/productivity/pdf/references/ocr-extraction.md", "hermes-pdf-pymupdf-venv"),
    ("skills/productivity/pdf/references/ocr-extraction.md", "hermes-pdf-marker-venv"),
]

pytestmark = [
    pytest.mark.platforms("posix"),  # the blocks are POSIX shell
    pytest.mark.skipif(not all(map(shutil.which, TOOLS)), reason="a POSIX tool the blocks use is missing"),
]


def _system_path():
    """Only the directories of the POSIX tools the blocks use, so no real hermes/python leaks in."""
    return os.pathsep.join(dict.fromkeys(os.path.dirname(shutil.which(tool)) for tool in TOOLS))


def _setup_block(document, venv):
    """The setup lines of the fenced block that publishes ``venv``, from its first line to ``fi``/``export PY``."""
    for chunk in (REPO / document).read_text(encoding="utf-8").split("```bash\n")[1:]:
        code = textwrap.dedent(chunk.split("```", 1)[0])
        if f"readlink {venv})" not in code:
            continue
        lines = code.splitlines()
        start = next(i for i, line in enumerate(lines)
                     if line.startswith(('python -c "import', "if command -v hermes")))
        end = max(i for i, line in enumerate(lines) if line in ("fi", "export PY"))
        return "\n".join(lines[start:end + 1]) + "\n"
    raise AssertionError(f"{document}: no setup block publishes {venv}")


def _script(path, body):
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _venv(directory, healthy):
    """A stand-in venv whose interpreter passes (or fails) every import check and pip install."""
    (directory / "bin").mkdir(parents=True)
    _script(directory / "bin" / "python", "exit 0\n" if healthy else "exit 1\n")


def _sandbox(tmp_path, *, hermes=None, before_stage=""):
    """A HOME and a PATH for one block: ``python`` lacks every library and ``python3 -m venv``
    makes a stub venv. ``before_stage`` runs inside the block's ``$HOME/.cache`` right before it
    creates its private stage, i.e. after its own import check failed."""
    system_path = _system_path()
    if shutil.which("hermes", path=system_path):
        pytest.skip("a hermes on the system PATH would take the PM branch")
    home, stubs = tmp_path / "home", tmp_path / "stubs"
    home.mkdir()
    stubs.mkdir()
    _script(stubs / "python", "exit 1\n")
    _script(stubs / "python3", textwrap.dedent(f"""\
        if [ "$1 $2" = "-m venv" ]; then mkdir -p "$3/bin" && printf '#!/bin/sh\\nexit 0\\n' > "$3/bin/python" && chmod +x "$3/bin/python"; exit; fi
        exec {shlex.quote(sys.executable)} "$@"
        """))
    _script(stubs / "mktemp", f"{before_stage}\nexec {shlex.quote(shutil.which('mktemp'))} \"$@\"\n")
    if hermes is not None:
        _script(stubs / "hermes", f"echo {hermes}\n")
    return home, {"HOME": str(home), "PATH": f"{stubs}{os.pathsep}{system_path}", "LC_ALL": "C"}


def _run(script, env, cwd):
    result = subprocess.run([shutil.which("bash"), "-c", script], env=env, cwd=cwd, capture_output=True, check=False,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("document,venv", BLOCKS)
def test_block_exports_py_for_the_next_terminal_call(tmp_path, document, venv):
    # The terminal tool carries only `export -p` into the next call, so an unexported PY is
    # empty there and every `"$PY" scripts/...` line fails.
    pm = tmp_path / "side-env"
    _venv(pm, healthy=True)
    home, env = _sandbox(tmp_path, hermes=pm / "bin/python")
    exported = _run(_setup_block(document, venv) + "export -p\n", env, home)
    assert "PY=" in exported and "/side-env/bin/python" in exported, exported


def _document_python(interpreter, version):
    # Run the actual import probe with local stand-ins for the document libraries.
    libraries = interpreter.parent / "lib"
    libraries.mkdir()
    for module in ("docx", "openpyxl", "pptx", "reportlab", "pdfplumber", "pypdfium2"):
        (libraries / f"{module}.py").touch()
    (libraries / "pypdf.py").write_text(f"__version__ = {version!r}\n", encoding="utf-8")
    _script(interpreter, f'PYTHONPATH={shlex.quote(str(libraries))} exec {shlex.quote(sys.executable)} -S "$@"\n')


DOCUMENT_BLOCKS = [entry for entry in BLOCKS if entry[1] == "hermes-docs-venv"]


@pytest.mark.parametrize("document,venv", DOCUMENT_BLOCKS)
@pytest.mark.parametrize("version,replace", [("6.21.4", True), ("7.2.0", False)])
def test_document_cache_requires_a_fixed_pdf_reader(tmp_path, document, venv, version, replace):
    home, env = _sandbox(tmp_path)
    cache = home / ".cache"
    old = f"{venv}.OLDPDF"
    _venv(cache / old, healthy=True)
    _document_python(cache / old / "bin/python", version)
    (cache / venv).symlink_to(old)
    _run(_setup_block(document, venv), env, home)
    assert (os.readlink(cache / venv) != old) is replace
    # An otherwise working generation may still be serving another caller.
    assert (cache / old / "bin/python").is_file()


@pytest.mark.parametrize("document,venv", DOCUMENT_BLOCKS)
def test_failed_upgrade_does_not_select_an_old_pdf_reader(tmp_path, document, venv):
    home, env = _sandbox(tmp_path)
    cache = home / ".cache"
    old = f"{venv}.OLDPDF"
    _venv(cache / old, healthy=True)
    _document_python(cache / old / "bin/python", "7.1.1")
    (cache / venv).symlink_to(old)
    _script(tmp_path / "stubs/python3", "exit 1\n")
    script = _setup_block(document, venv)
    assert _run(script + 'echo "selected=$PY"\n', env, home).strip() == "selected="
    assert os.readlink(cache / venv) == old
    assert (cache / old / "bin/python").is_file()


def test_pdf_skill_falls_back_from_an_affected_system_reader(tmp_path):
    pm = tmp_path / "side-env"
    _venv(pm, healthy=True)
    home, env = _sandbox(tmp_path, hermes=pm / "bin/python")
    _document_python(tmp_path / "stubs/python", "7.1.1")
    script = _setup_block("skills/productivity/pdf/SKILL.md", "hermes-docs-venv")
    assert _run(script + 'echo "$PY"\n', env, home).strip() == str(pm / "bin/python")


def test_pdf_skill_rejects_a_stale_pm_interpreter(tmp_path):
    pm = tmp_path / "side-env"
    _venv(pm, healthy=True)
    _document_python(pm / "bin/python", "7.1.1")
    home, env = _sandbox(tmp_path, hermes=pm / "bin/python")
    setup = _setup_block("skills/productivity/pdf/SKILL.md", "hermes-docs-venv")
    assert _run(setup + 'echo "selected=$PY"\n', env, home).strip() == "selected="


@pytest.mark.parametrize("version,allowed", [("6.21.4", False), ("7.2.0", True)])
def test_pdf_powershell_checks_the_managed_reader_before_export(tmp_path, version, allowed):
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    pm = tmp_path / "side env"
    interpreter = pm / "bin/python"
    _venv(pm, healthy=True)
    _document_python(interpreter, version)
    home, env = _sandbox(tmp_path, hermes=shlex.quote(str(interpreter)))
    env.update(PY="old-interpreter", POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off")
    document = (REPO / "skills/productivity/pdf/SKILL.md").read_text(encoding="utf-8")
    block = textwrap.dedent(document.split("```powershell\n", 1)[1].split("```", 1)[0])
    script = "try {\n" + block + "\n} catch { if ($env:PY) { exit 2 }; 'rejected'; exit 0 }\n$env:PY"
    result = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=home, env=env, text=True, capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (str(interpreter) if allowed else "rejected")


@pytest.mark.parametrize("document,venv", BLOCKS)
def test_late_builder_keeps_the_env_another_caller_just_published(tmp_path, document, venv):
    # Another caller publishes a working build between this caller's failed import check and
    # its stage: this caller must not replace it and delete it under that caller.
    published = f"{venv}.PUBLSH"
    publish = (f'[ -e {published} ] || {{ mkdir -p {published}/bin && printf "#!/bin/sh\\nexit 0\\n" '
               f'> {published}/bin/python && chmod +x {published}/bin/python && ln -s {published} {venv}; }}')
    home, env = _sandbox(tmp_path, before_stage=publish)
    _run(_setup_block(document, venv), env, home)
    cache = home / ".cache"
    assert (cache / published / "bin" / "python").is_file()
    assert os.readlink(cache / venv) == published
    assert sorted(p.name for p in cache.iterdir()) == [venv, published]


@pytest.mark.parametrize("document,venv", BLOCKS)
def test_broken_published_env_is_replaced_and_removed(tmp_path, document, venv):
    home, env = _sandbox(tmp_path)
    cache = home / ".cache"
    _venv(cache / f"{venv}.BROKEN", healthy=False)
    (cache / venv).symlink_to(f"{venv}.BROKEN")
    _run(_setup_block(document, venv), env, home)
    fresh = os.readlink(cache / venv)
    assert fresh.startswith(f"{venv}.") and fresh != f"{venv}.BROKEN"
    assert sorted(p.name for p in cache.iterdir()) == sorted([venv, fresh])


@pytest.mark.parametrize("document,venv", [block for block in BLOCKS if block[1] == "hermes-docs-venv"])
def test_published_env_with_an_outdated_pypdf_is_rebuilt_once(tmp_path, document, venv):
    # pypdf 6 still imports, so a check of the imports alone keeps a sandbox on it after the pin moves.
    home, env = _sandbox(tmp_path)
    cache, outdated = home / ".cache", f"{venv}.PYPDF6"
    # An interpreter that evaluates each check against its own stub libraries; `pip install` sets pypdf's version.
    template = tmp_path / "python-template"
    _script(template, textwrap.dedent(f"""\
        libs="${{0%/bin/python}}/libs"
        if [ "$1 $2" = "-m pip" ]; then
          mkdir -p "$libs"
          for arg in "$@"; do case "$arg" in pypdf==*) echo "__version__ = '${{arg#pypdf==}}'" > "$libs/pypdf.py" ;; esac; done
          for lib in docx openpyxl pptx reportlab pdfplumber pypdfium2; do : > "$libs/$lib.py"; done
          exit
        fi
        PYTHONPATH="$libs" exec {shlex.quote(sys.executable)} "$@"
        """))
    _script(tmp_path / "stubs" / "python3", textwrap.dedent(f"""\
        if [ "$1 $2" = "-m venv" ]; then mkdir -p "$3/bin" && cat {shlex.quote(str(template))} > "$3/bin/python" && chmod +x "$3/bin/python"; exit; fi
        exec {shlex.quote(sys.executable)} "$@"
        """))
    _run(f'python3 -m venv .cache/{outdated} && .cache/{outdated}/bin/python -m pip install pypdf==6.21.4', env, home)
    (cache / venv).symlink_to(outdated)

    _run(_setup_block(document, venv), env, home)
    fresh = os.readlink(cache / venv)
    assert fresh != outdated
    # The superseded generation still imports, so a caller already using it keeps it.
    assert sorted(p.name for p in cache.iterdir()) == sorted([venv, fresh, outdated])

    _run(_setup_block(document, venv), env, home)
    assert os.readlink(cache / venv) == fresh  # the build it just installed passes its own check
