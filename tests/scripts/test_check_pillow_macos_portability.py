"""Tests for the macOS Pillow portability guard."""


def test_linked_paths_parses_otool_output(monkeypatch, tmp_path):
    from scripts.ci import check_pillow_macos_portability as guard

    extension = tmp_path / "_webp.so"
    extension.write_bytes(b"extension")

    class Result:
        stdout = f"{extension}:\n\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)\n"

    monkeypatch.setattr(guard.subprocess, "run", lambda *args, **kwargs: Result())
    assert guard.linked_paths(extension) == ("/usr/lib/libSystem.B.dylib",)


def test_check_rejects_nonportable_dependency(monkeypatch, tmp_path):
    from scripts.ci import check_pillow_macos_portability as guard

    extensions = [tmp_path / "_imaging.so", tmp_path / "_webp.so"]
    for extension in extensions:
        extension.write_bytes(b"extension")
    monkeypatch.setattr(guard, "_extension_paths", lambda _python: extensions)
    monkeypatch.setattr(guard, "linked_paths", lambda extension: (
        "/opt/homebrew/opt/jpeg-turbo/lib/libjpeg.8.dylib" if extension == extensions[0]
        else "/usr/lib/libSystem.B.dylib",
    ))

    import pytest

    with pytest.raises(RuntimeError, match="non-portable"):
        guard.check("python")


def test_check_accepts_portable_dependencies_in_optional_extensions(monkeypatch, tmp_path):
    from scripts.ci import check_pillow_macos_portability as guard

    extensions = [tmp_path / name for name in ("_imaging.so", "_webp.so", "_imagingft.so")]
    for extension in extensions:
        extension.write_bytes(b"extension")
    monkeypatch.setattr(guard, "_extension_paths", lambda _python: extensions)
    monkeypatch.setattr(guard, "linked_paths", lambda extension: (
        "@rpath/libwebp.dylib" if extension == extensions[1] else "@loader_path/libSystem.B.dylib",
    ))

    guard.check("python")


def test_extension_paths_requires_jpeg_and_webp(monkeypatch):
    from scripts.ci import check_pillow_macos_portability as guard

    class Result:
        stdout = "/tmp/_imaging.cpython-314-darwin.so\n"

    monkeypatch.setattr(guard.subprocess, "run", lambda *args, **kwargs: Result())
    import pytest

    with pytest.raises(RuntimeError, match="JPEG/WebP"):
        guard._extension_paths("python")
