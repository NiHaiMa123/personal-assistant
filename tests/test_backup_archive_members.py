import io
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.backup_archive import _members, unpack
from assistant_cli.backup import ARCHIVE_STORES, STORE_FILES


class ArchiveMembers(unittest.TestCase):
    def verify(self, names, *, expected=None, directory=None, link=None):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with tarfile.open(root / "test.tar", "w:") as arc:
                for name in names:
                    item = tarfile.TarInfo(name)
                    item.size = 1
                    arc.addfile(item, io.BytesIO(b"x"))
                if directory:
                    item = tarfile.TarInfo(directory)
                    item.type = tarfile.DIRTYPE
                    arc.addfile(item)
                if link:
                    item = tarfile.TarInfo(link)
                    item.type = tarfile.SYMTYPE
                    item.linkname = "../../outside"
                    arc.addfile(item)
            return unpack(root / "test.tar", root / "plain", member_limit=100, expect_stores=expected)

    def test_exact_legacy_and_six(self):
        self.assertEqual(self.verify(_members(STORE_FILES), expected=5), STORE_FILES)
        self.assertEqual(self.verify(_members(ARCHIVE_STORES), expected=6), ARCHIVE_STORES)

    def test_partial_extra_store_cannot_downgrade_to_legacy(self):
        for extra in ("qq-delivery/ledger.sqlite", "qq-delivery/manifest.json"):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.verify(_members(STORE_FILES) | {extra})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.verify(_members(STORE_FILES), directory="qq-delivery")

    def test_unlisted_or_duplicate_file_and_symlink(self):
        members = sorted(_members(ARCHIVE_STORES))
        for filename in (members[0], "../outside", "workspace/note.txt"):
            with self.assertRaisesRegex(ValueError, "unexpected"):
                self.verify(members + [filename])
        with self.assertRaisesRegex(ValueError, "unexpected"):
            self.verify(members[:-1], link=members[-1])
