"""Tests for the static macOS Pillow codec staging helper."""

from pathlib import Path

import pytest


def _formula(tmp_path: Path, name: str, headers: tuple[str, ...], archives: tuple[str, ...]) -> Path:
    root = tmp_path / name
    (root / "include" / ("webp" if name == "webp" else "")).mkdir(parents=True)
    (root / "lib").mkdir()
    for header in headers:
        path = root / "include" / ("webp" if name == "webp" else "") / header
        path.write_text(header, encoding="utf-8")
    for archive in archives:
        (root / "lib" / archive).write_bytes(archive.encode())
    return root


def test_stage_copies_only_portable_headers_and_static_archives(tmp_path):
    from scripts.ci import stage_macos_pillow_codecs as codecs
    from scripts.ci.stage_macos_pillow_codecs import (
        JPEG_ARCHIVES,
        JPEG_HEADERS,
        WEBP_ARCHIVES,
        WEBP_SUPPORT_ARCHIVE,
        stage,
    )

    webp_headers = ("decode.h", "encode.h", "mux.h", "demux.h", "types.h")
    jpeg = _formula(tmp_path, "jpeg", JPEG_HEADERS, JPEG_ARCHIVES)
    webp = _formula(tmp_path, "webp", webp_headers, (*WEBP_ARCHIVES, WEBP_SUPPORT_ARCHIVE))
    def combine(command, **_kwargs):
        output = Path(command[command.index("-o") + 1])
        output.write_bytes(b"combined-webp")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(codecs.subprocess, "run", combine)
    try:
        out = stage(jpeg_prefix=jpeg, webp_prefix=webp, out=tmp_path / "staged")
    finally:
        monkeypatch.undo()

    assert out == tmp_path / "staged"
    assert sorted(path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()) == sorted(
        [*(f"include/{name}" for name in JPEG_HEADERS),
         *(f"include/webp/{name}" for name in webp_headers),
         *(f"lib/{name}" for name in JPEG_ARCHIVES),
         *(f"lib/{name}" for name in WEBP_ARCHIVES)]
    )
    assert (out / "lib/libjpeg.a").read_bytes() == b"libjpeg.a"
    assert (out / "lib/libwebp.a").read_bytes() == b"combined-webp"
    assert not (out / "lib/libsharpyuv.a").exists()


def test_stage_refuses_missing_static_archive(tmp_path):
    from scripts.ci.stage_macos_pillow_codecs import JPEG_ARCHIVES, JPEG_HEADERS, stage

    webp_headers = ("decode.h", "encode.h", "mux.h", "demux.h", "types.h")
    jpeg = _formula(tmp_path, "jpeg", JPEG_HEADERS, ())
    webp = _formula(tmp_path, "webp", webp_headers, ("libsharpyuv.a", "libwebp.a", "libwebpdemux.a", "libwebpmux.a"))
    with pytest.raises(RuntimeError, match="required static Pillow codec input"):
        stage(jpeg_prefix=jpeg, webp_prefix=webp, out=tmp_path / "staged")
