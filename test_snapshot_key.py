import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import snapshot_key


ROOT = Path(__file__).resolve().parent


class SnapshotKeyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def command(self, path):
        return subprocess.run([sys.executable, "-B", "-m", "snapshot_key", str(path)],
                              cwd=ROOT, capture_output=True, text=True, timeout=15)

    def test_generator_uses_secure_random_source(self):
        path = self.root / "key"
        value = b"synthetic-key-" + b"x" * 18
        with patch.object(snapshot_key.secrets, "token_bytes", return_value=value) as generator:
            snapshot_key.create_key(str(path))
        generator.assert_called_once_with(32)
        self.assertEqual(path.read_bytes(), value)
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_generated_key_works_with_review_cli(self):
        key = self.root / "key"
        result = self.command(key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(key.read_bytes()), 32)
        source = self.root / "services.csv"
        mapping = self.root / "services_service_mapping.csv"
        source.write_text("id\n1\n", encoding="utf-8")
        mapping.write_text("path,input_files_field\n,\nid,id\n", encoding="utf-8")
        process = subprocess.run([sys.executable, "-B", "-m", "mapping_review", "--source", str(source),
                                  "--mapping", str(mapping), "--snapshot-key-file", str(key)],
                                 cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn(key.read_bytes().hex(), process.stdout + process.stderr)

    def test_separate_new_keys_differ(self):
        first, second = self.root / "first", self.root / "second"
        self.assertEqual(self.command(first).returncode, 0)
        self.assertEqual(self.command(second).returncode, 0)
        self.assertNotEqual(first.read_bytes(), second.read_bytes())

    def test_existing_file_is_not_overwritten(self):
        path = self.root / "key"
        original = b"existing user file"
        path.write_bytes(original)
        result = self.command(path)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(hasattr(os, "symlink"), "symbolic links unavailable")
    def test_existing_symlink_is_not_followed(self):
        target = self.root / "target"
        target.write_bytes(b"existing user file")
        path = self.root / "key"
        path.symlink_to(target)
        result = self.command(path)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(target.read_bytes(), b"existing user file")
        self.assertTrue(path.is_symlink())

    def test_missing_parent_directory_is_an_error(self):
        result = self.command(self.root / "missing" / "key")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr)

    @unittest.skipUnless(os.name == "posix", "POSIX creation masks unavailable")
    def test_restrictive_creation_mask_fails_without_a_key(self):
        path = self.root / "key"
        result = subprocess.run([sys.executable, "-B", "-m", "snapshot_key", str(path)],
                                cwd=ROOT, capture_output=True, text=True, timeout=15,
                                preexec_fn=lambda: os.umask(0o777))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("creation mask", result.stderr)
        self.assertFalse(path.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(os.name == "posix", "POSIX creation masks unavailable")
    def test_private_creation_mask_produces_a_readable_key(self):
        path = self.root / "key"
        result = subprocess.run([sys.executable, "-B", "-m", "snapshot_key", str(path)],
                                cwd=ROOT, capture_output=True, text=True, timeout=15,
                                preexec_fn=lambda: os.umask(0o077))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(path.read_bytes()), 32)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_partial_write_is_cleaned_and_can_be_retried(self):
        path = self.root / "key"
        original_write = os.write
        calls = 0

        def failing_write(descriptor, data):
            nonlocal calls
            calls += 1
            if calls == 1:
                return original_write(descriptor, data[:4])
            raise OSError("synthetic write failure")

        with patch.object(snapshot_key.os, "write", side_effect=failing_write):
            with self.assertRaisesRegex(OSError, "synthetic write failure"):
                snapshot_key.create_key(str(path))
        self.assertFalse(path.exists())
        self.assertEqual(list(self.root.iterdir()), [])
        snapshot_key.create_key(str(path))
        self.assertEqual(len(path.read_bytes()), 32)

    def test_short_writes_are_completed(self):
        path = self.root / "key"
        original_write = os.write
        with patch.object(snapshot_key.os, "write", side_effect=lambda fd, data: original_write(fd, data[:3])):
            snapshot_key.create_key(str(path))
        self.assertEqual(len(path.read_bytes()), 32)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_zero_length_write_is_an_error_and_is_cleaned(self):
        path = self.root / "key"
        with patch.object(snapshot_key.os, "write", return_value=0):
            with self.assertRaisesRegex(OSError, "complete snapshot key"):
                snapshot_key.create_key(str(path))
        self.assertFalse(path.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_link_failure_leaves_no_key_or_staging_files(self):
        path = self.root / "key"
        with patch.object(snapshot_key.os, "link", side_effect=OSError("synthetic link failure")):
            with self.assertRaisesRegex(OSError, "synthetic link failure"):
                snapshot_key.create_key(str(path))
        self.assertFalse(path.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_destination_created_during_generation_is_not_overwritten(self):
        path = self.root / "key"
        original_link = os.link
        original = b"another file"

        def competing_link(source, destination):
            path.write_bytes(original)
            return original_link(source, destination)

        with patch.object(snapshot_key.os, "link", side_effect=competing_link):
            with self.assertRaises(FileExistsError):
                snapshot_key.create_key(str(path))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
