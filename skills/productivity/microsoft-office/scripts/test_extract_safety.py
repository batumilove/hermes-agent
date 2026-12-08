import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import warnings
import zipfile

# Image extraction only uses zipfile, so the tests can run without python-docx.
with patch.dict(sys.modules, {"docx": SimpleNamespace(Document=None)}):
    from docx_read import extract_images


class ExtractSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.out = self.root / "out"
        self.out.mkdir()

    def extract(self, *members):
        archive = self.root / "test.docx"
        with zipfile.ZipFile(archive, "w") as zf:
            for name, data in members:
                zf.writestr(name, data)
        return [Path(path) for path in extract_images(str(archive), str(self.out))]

    def test_keeps_basename(self):
        paths = self.extract(("word/media/nested/sample.png", b"image"))
        self.assertEqual(paths, [self.out / "sample.png"])
        self.assertEqual(paths[0].read_bytes(), b"image")

    def test_existing_file(self):
        existing = self.out / "sample.png"
        existing.write_bytes(b"original")
        paths = self.extract(("word/media/sample.png", b"image"))
        self.assertEqual(paths, [self.out / "sample-1.png"])
        self.assertEqual(paths[0].read_bytes(), b"image")
        self.assertEqual(existing.read_bytes(), b"original")

    def test_symlink_collision(self):
        original = self.root / "original.png"
        original.write_bytes(b"original")
        link = self.out / "sample.png"
        link.symlink_to(original)
        for suffix, nofollow in enumerate((getattr(os, "O_NOFOLLOW", 0), 0), 1):
            with self.subTest(nofollow=nofollow), patch.object(os, "O_NOFOLLOW", nofollow, create=True):
                paths = self.extract(("word/media/sample.png", b"image"))
                self.assertEqual(paths, [self.out / f"sample-{suffix}.png"])
                self.assertEqual(paths[0].read_bytes(), b"image")
                self.assertEqual(original.read_bytes(), b"original")
                self.assertTrue(link.is_symlink())

    def test_parent_component(self):
        paths = self.extract(("word/media/../evil", b"image"))
        self.assertEqual(paths, [self.out / "evil"])
        self.assertEqual(paths[0].read_bytes(), b"image")
        self.assertFalse((self.root / "evil").exists())

    def test_same_basename(self):
        paths = self.extract(("word/media/first/sample.png", b"first"),
                             ("word/media/second/sample.png", b"second"))
        self.assertEqual(paths, [self.out / "sample.png", self.out / "sample-1.png"])
        self.assertEqual([path.read_bytes() for path in paths], [b"first", b"second"])

    def test_repeated_zip_name(self):
        name = "word/media/sample.png"
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
            paths = self.extract((name, b"first"), (name, b"second"))
        self.assertEqual(paths, [self.out / "sample.png", self.out / "sample-1.png"])
        self.assertEqual([path.read_bytes() for path in paths], [b"first", b"second"])

    def test_empty_and_dot_names(self):
        paths = self.extract(("word/media/", b""), ("word/media/.", b"image"),
                             ("word/media/..", b"image"))
        self.assertEqual(paths, [])
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
