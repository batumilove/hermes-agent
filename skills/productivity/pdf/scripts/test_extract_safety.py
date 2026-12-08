import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from pdf_meta import _write_exclusive


class ExtractSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.out = self.root / "out"
        self.out.mkdir()

    def test_keeps_basename(self):
        target = _write_exclusive(self.out, "nested/sample.bin", b"attachment")
        self.assertEqual(target, self.out / "sample.bin")
        self.assertEqual(target.read_bytes(), b"attachment")

    def test_existing_file(self):
        existing = self.out / "sample.bin"
        existing.write_bytes(b"original")
        target = _write_exclusive(self.out, "sample.bin", b"attachment")
        self.assertEqual(target, self.out / "sample-1.bin")
        self.assertEqual(target.read_bytes(), b"attachment")
        self.assertEqual(existing.read_bytes(), b"original")

    def test_symlink_collision(self):
        original = self.root / "original.bin"
        original.write_bytes(b"original")
        link = self.out / "sample.bin"
        link.symlink_to(original)
        for suffix, nofollow in enumerate((getattr(os, "O_NOFOLLOW", 0), 0), 1):
            with self.subTest(nofollow=nofollow), patch.object(os, "O_NOFOLLOW", nofollow, create=True):
                target = _write_exclusive(self.out, "sample.bin", b"attachment")
                self.assertEqual(target, self.out / f"sample-{suffix}.bin")
                self.assertEqual(target.read_bytes(), b"attachment")
                self.assertEqual(original.read_bytes(), b"original")
                self.assertTrue(link.is_symlink())

    def test_parent_component(self):
        target = _write_exclusive(self.out, "../evil", b"attachment")
        self.assertEqual(target, self.out / "evil")
        self.assertEqual(target.read_bytes(), b"attachment")
        self.assertFalse((self.root / "evil").exists())

    def test_same_basename(self):
        first = _write_exclusive(self.out, "first/sample.bin", b"first")
        second = _write_exclusive(self.out, "second/sample.bin", b"second")
        self.assertEqual((first, second), (self.out / "sample.bin", self.out / "sample-1.bin"))
        self.assertEqual((first.read_bytes(), second.read_bytes()), (b"first", b"second"))

    def test_empty_and_dot_names(self):
        for name, expected in (("", "attachment.bin"), (".", "attachment-1.bin"),
                               ("..", "attachment-2.bin")):
            with self.subTest(name=name):
                target = _write_exclusive(self.out, name, b"attachment")
                self.assertEqual(target, self.out / expected)
                self.assertEqual(target.read_bytes(), b"attachment")


if __name__ == "__main__":
    unittest.main()
