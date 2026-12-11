"""Fast checks for the restore preflight used by the isolation drill."""

from pathlib import Path
import tempfile
import unittest

from archive import Archive, RestoreRefused


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = Archive.write(directory / "run.dump", b"archive data", "source-system")

    def test_rejects_damaged_archive_before_restore(self):
        self.archive.path.write_bytes(b"archive")
        with self.assertRaisesRegex(RestoreRefused, "digest"):
            self.archive.restore_input("different-system", empty=True)

    def test_restore_requires_a_distinct_empty_target(self):
        with self.assertRaisesRegex(RestoreRefused, "source"):
            self.archive.restore_input("source-system", empty=True)
        with self.assertRaisesRegex(RestoreRefused, "empty"):
            self.archive.restore_input("different-system", empty=False)
        self.assertEqual(self.archive.restore_input("different-system", empty=True), b"archive data")
