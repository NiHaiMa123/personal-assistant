"""Workspace archive checks; all outputs remain in disposable directories."""
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import backup_workspace as ws
from assistant_cli.backup import STORE_FILES, ARCHIVE_STORES
from assistant_cli.backup_archive import _members, unpack


class WorkspaceArchive(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "capture requires %s" % "Linux file descriptors")
    def test_only_explicit_owned_regular_files(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            root.mkdir(mode=0o700)
            (root / "notes.txt").write_bytes(b"x")
            (root / "ignored.pdf").write_bytes(b"something else")
            sink = io.BytesIO()
            with tarfile.open(fileobj=sink, mode="w:") as arc:
                self.assertEqual(ws.add(arc, root, ["notes.txt"], 100000), 1)
            sink.seek(0)
            with tarfile.open(fileobj=sink) as arc:
                self.assertEqual(set(arc.getnames()), {ws.MANIFEST, ws.PREFIX + "notes.txt"})

    @unittest.skipUnless(os.name == "posix", "capture requires Linux file descriptors")
    def test_links_and_writable_root_refused(self):
        with TemporaryDirectory() as tmp:
            place = Path(tmp)
            root = place / "workspace"
            root.mkdir(mode=0o700)
            (place / "private.txt").write_bytes(b"x")
            os.symlink(place / "private.txt", root / "soft.txt")
            os.link(place / "private.txt", root / "hard.txt")
            os.symlink(place, root / "folder")
            for names in (["soft.txt"], ["hard.txt"], ["folder/private.txt"]):
                with tarfile.open(fileobj=io.BytesIO(), mode="w:") as arc, self.assertRaises((OSError, ValueError)):
                    ws.add(arc, root, names, 100000)
            root.chmod(0o750)
            with tarfile.open(fileobj=io.BytesIO(), mode="w:") as arc, self.assertRaisesRegex(ValueError, "private"):
                ws.add(arc, root, ["hard.txt"], 100000)

    def test_manifest_verifies_identity_and_prevents_downgrade(self):
        path = "sub/notes.txt"
        manifest = {"format": 1, "files": [{"path":path,"size":1,"sha256":hashlib.sha256(b"x").hexdigest()}]}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "input.tar"
            for num, stores, content, include, message in (
                (1, ARCHIVE_STORES, b"x", True, None),
                (2, ARCHIVE_STORES, b"y", True, "checksum differs"),
                (3, ARCHIVE_STORES, b"x", False, "membership differs"),
                (4, STORE_FILES, b"x", True, "requires the six-store"),
            ):
                with tarfile.open(archive, mode="w:") as arc:
                    for member in _members(stores):
                        ws._member(arc, member, b"s")
                    if include:
                        ws._member(arc, ws.PREFIX + path, content)
                    ws._member(arc, ws.MANIFEST, json.dumps(manifest).encode())
                if message:
                    with self.assertRaisesRegex(ValueError, message):
                        unpack(archive, root / str(num), member_limit=1024, expect_workspace=True)
                else:
                    self.assertEqual(unpack(archive, root / str(num), member_limit=1024, expect_workspace=True), stores)

    def test_workspace_names_fail_closed(self):
        for paths in (["../../../a.txt"], ["C:foo.txt"], ["a/.git/test.md"], ["con.txt"],
                      ["a.txt", "A.TXT"], ["notes.txt", "notes.txt/inside.md"], ["key.pem"]):
            with self.assertRaises(ValueError):
                ws._names(paths)
