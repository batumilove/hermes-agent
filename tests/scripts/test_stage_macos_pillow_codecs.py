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


def test_stage_copies_only_portable_headers_and_static_archives(tmp_path, monkeypatch):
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
    commands = []
    def combine(command, **_kwargs):
        commands.append(command)
        output = Path(command[command.index("-o") + 1])
        output.write_bytes(b"combined-webp")

    monkeypatch.setattr(codecs.subprocess, "run", combine)
    out = stage(jpeg_prefix=jpeg, webp_prefix=webp, out=tmp_path / "staged")

    assert out == tmp_path / "staged"
    assert sorted(path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()) == sorted(
        [*(f"include/{name}" for name in JPEG_HEADERS),
         *(f"include/webp/{name}" for name in webp_headers),
         *(f"lib/{name}" for name in JPEG_ARCHIVES),
         *(f"lib/{name}" for name in WEBP_ARCHIVES), f"lib/{WEBP_SUPPORT_ARCHIVE}"])
    assert (out / "lib/libjpeg.a").read_bytes() == b"libjpeg.a"
    assert (out / "lib/libwebp.a").read_bytes() == b"combined-webp"
    assert (out / "lib/libsharpyuv.a").read_bytes() == b"libsharpyuv.a"

    command = commands[0]
    assert command[:4] == ["libtool", "-static", "-o", str(out / "lib/libwebp-combined.a.combined")]
    assert command[-2:] == [str(out / "lib/libwebp.a"), str(out / "lib/libsharpyuv.a")]


def test_stage_refuses_missing_static_archive(tmp_path):
    from scripts.ci.stage_macos_pillow_codecs import JPEG_ARCHIVES, JPEG_HEADERS, stage

    webp_headers = ("decode.h", "encode.h", "mux.h", "demux.h", "types.h")
    jpeg = _formula(tmp_path, "jpeg", JPEG_HEADERS, ())
    webp = _formula(tmp_path, "webp", webp_headers, ("libsharpyuv.a", "libwebp.a", "libwebpdemux.a", "libwebpmux.a"))
    with pytest.raises(RuntimeError, match="required static Pillow codec input"):
        stage(jpeg_prefix=jpeg, webp_prefix=webp, out=tmp_path / "staged")


def test_stage_combines_optional_codec_dependencies(tmp_path, monkeypatch):
    from scripts.ci import stage_macos_pillow_codecs as codecs
    from scripts.ci.stage_macos_pillow_codecs import JPEG_ARCHIVES, JPEG_HEADERS, WEBP_ARCHIVES, WEBP_SUPPORT_ARCHIVE, stage

    webp_headers = ("decode.h", "encode.h", "mux.h", "demux.h", "types.h")
    jpeg = _formula(tmp_path, "jpeg", JPEG_HEADERS, JPEG_ARCHIVES)
    webp = _formula(tmp_path, "webp", webp_headers, (*WEBP_ARCHIVES, WEBP_SUPPORT_ARCHIVE))
    tiff = _formula(tmp_path, "libtiff", ("tiff.h", "tiffio.h"), ("libtiff.a", "libzstd.a"))
    commands = []

    def combine(command, **_kwargs):
        commands.append(command)
        output = Path(command[command.index("-o") + 1])
        output.write_bytes(b"combined")

    monkeypatch.setattr(codecs.subprocess, "run", combine)
    out = stage(jpeg_prefix=jpeg, webp_prefix=webp, out=tmp_path / "staged",
                optional_prefixes={"libtiff": tiff})

    assert out / "include/tiff.h" in out.rglob("*")
    assert (out / "lib/libtiff.a").read_bytes() == b"combined"
    assert len(commands) == 2
    tiff_command = commands[1]
    assert str(out / "lib/libtiff.a") in tiff_command
    assert str(out / "lib/libzstd.a") in tiff_command
