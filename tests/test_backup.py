from contextlib import closing
import io
from pathlib import Path
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.__main__ import connect, recall, remember, forget
from assistant_cli.backup import DATABASE, restore, snapshot
from assistant_cli.tasks import init, set_task, sweep, claim, accepted, close_task
from assistant_cli.profile import packet
from assistant_cli.turn_preview import prepare
from deploy.offhost_restore import unpack
from assistant_cli import knowledge_queue as queue
from assistant_cli.queue_recovery import audit


class RecoveryDrillTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.path = self.root / DATABASE
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init(self.db)

    def task(self,key):
        set_task(self.db, task_id=key,title="Check fictional service",due=500,
                 opens=100,closes=450,evidence="reported",source="synthetic",
                 now=10,expected=0)

    def put(self,value,now):
        remember(self.db,scope="fixture",kind="fact",key="timezone",
                 value=value,source="synthetic",now=now)

    def snapshot(self,name):
        folder=self.root/name
        snapshot(self.path,folder,revision="a"*40,now=lambda:200)
        return folder

    def open_restore(self, folder):
        output = self.root/"quarantine"
        self.assertEqual(restore(folder,output,now=lambda:250)["status"],"review_only")
        db=connect(output/DATABASE)
        self.addCleanup(db.close)
        init(db)
        return db

    def test_current_wal_snapshot_restores_evidence_and_delivery_history(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.put("synthetic version one",20)
        self.put("synthetic version two",30)
        for key in ("accepted","unknown","pending"):
            self.task(key)
        sweep(self.db,110)
        self.assertIsNotNone(claim(self.db,"accepted",1,111))
        self.assertTrue(accepted(self.db,"accepted",1,"synthetic-ack",112))
        self.assertIsNotNone(claim(self.db,"unknown",1,113))
        restored=self.open_restore(self.snapshot("current"))
        self.assertEqual(recall(restored,scope="fixture",query="timezone",now=260)[0]["value"],
                         "synthetic version two")
        self.assertEqual([r["task_id"] for r in sweep(restored,260)],["pending"])
        self.assertIsNone(claim(restored,"pending",1,260))
        states=[tuple(row) for row in restored.execute("SELECT task_id,state FROM task_reminder ORDER BY task_id")]
        self.assertEqual(states,[("accepted","accepted"),("pending","preview"),("unknown","unknown")])

    def test_a_valid_older_snapshot_can_revive_records_but_cannot_claim(self):
        self.put("synthetic to forget",20)
        for key in ("completed","sent-later"):
            self.task(key)
        sweep(self.db,110)
        older=self.snapshot("old")
        forget(self.db,scope="fixture",kind="fact",key="timezone")
        close_task(self.db,"completed",expected=1,status="done",now=211)
        self.assertIsNotNone(claim(self.db,"sent-later",1,212))
        self.assertTrue(accepted(self.db,"sent-later",1,"synthetic-later",213))
        restored=self.open_restore(older)
        self.assertTrue(recall(restored,scope="fixture",query="timezone",now=260))
        self.assertEqual(len(sweep(restored,260)),2)
        self.assertIsNone(claim(restored,"completed",1,260))
        self.assertIsNone(claim(restored,"sent-later",1,260))

    def test_restore_refuses_to_overwrite_and_rejects_tampering(self):
        bundle=self.snapshot("candidate")
        existing=self.root/"existing"
        existing.mkdir()
        sentinel=existing/DATABASE
        sentinel.write_bytes(b"untouched")
        with self.assertRaises(FileExistsError):
            restore(bundle,existing)
        self.assertEqual(sentinel.read_bytes(),b"untouched")
        with (bundle/DATABASE).open("ab") as file:
            file.write(b"tampered")
        target=self.root/"failed"
        with self.assertRaisesRegex(ValueError,"checksum"):
            restore(bundle,target)
        self.assertFalse((target/DATABASE).exists())

    def test_auxiliary_store_mismatch_does_not_leave_a_bundle(self):
        with self.assertRaisesRegex(ValueError, "schema"):
            snapshot(self.path, self.root / "wrong", store="knowledge", revision="a" * 40)
        self.assertFalse((self.root / "wrong").exists())

    def test_queue_audit_distinguishes_missing_evidence_from_conflicting_metadata(self):
        source, survivor = self.root / "before.sqlite", self.root / "current.sqlite"
        for path, rows in ((source, [("same", 0), ("diverged", 1), ("old-only", 1)]),
                           (survivor, [("same", 0), ("diverged", 2), ("late", 0)])):
            with closing(sqlite3.connect(path)) as db:
                queue.init(db)
                for key, observed in rows:
                    queue.enqueue(db, evidence_id=key, topic="fixture", version="1",
                                  observed=observed, signal="correction")
        bundle, quarantine = self.root / "bundle", self.root / "quarantine"
        snapshot(source, bundle, store="knowledge", revision="a"*40)
        restore(bundle, quarantine)
        held = quarantine / "knowledge.sqlite3"
        with self.assertRaises(ValueError):
            audit(source, survivor)
        with self.assertRaises(ValueError):
            audit(held, held)
        missing = self.root / "missing.sqlite"
        with self.assertRaises(sqlite3.Error):
            audit(held, missing)
        self.assertFalse(missing.exists())
        before = [p.read_bytes() for p in (held, survivor)]
        diffs = []
        summary = audit(held, survivor, report=diffs.append)
        self.assertEqual(summary["total_ids"], 4)
        self.assertEqual({row["evidence_id"]: row["difference"] for row in diffs},
                         {"diverged": "metadata_conflict", "late": "current_only", "old-only": "recovered_only"})
        self.assertEqual([p.read_bytes() for p in (held, survivor)], before)

    def test_queue_audit_compares_a_legacy_snapshot_without_manual_review_column(self):
        legacy_source = self.root / "legacy-before.sqlite"
        with closing(sqlite3.connect(legacy_source)) as db:
            db.executescript("""
                CREATE TABLE knowledge_job (
                    id INTEGER PRIMARY KEY,
                    topic TEXT NOT NULL,
                    version TEXT NOT NULL,
                    token TEXT NOT NULL UNIQUE,
                    lease_until INTEGER NOT NULL,
                    completed INTEGER
                );
                CREATE TABLE knowledge_evidence (
                    evidence_id TEXT PRIMARY KEY NOT NULL,
                    topic TEXT NOT NULL,
                    version TEXT NOT NULL,
                    signal TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    observed INTEGER NOT NULL,
                    job_id INTEGER REFERENCES knowledge_job(id)
                );
            """)
            db.execute("""INSERT INTO knowledge_evidence
                (evidence_id,topic,version,signal,priority,observed)
                VALUES ('legacy','fixture','v1','correction',0,40)""")
            db.commit()
        current = self.root / "legacy-current.sqlite"
        with closing(sqlite3.connect(current)) as db:
            queue.init(db)
            queue.enqueue(db, evidence_id="legacy", topic="fixture", version="v1",
                          signal="correction", observed=40)
        bundle, quarantine = self.root / "legacy-bundle", self.root / "legacy-quarantine"
        snapshot(legacy_source, bundle, store="knowledge", revision="a" * 40)
        restore(bundle, quarantine)
        summary = audit(quarantine / "knowledge.sqlite3", current)
        self.assertEqual(summary["counts"], [
            {"difference": "same_evidence_state", "captured": "pending", "current": "pending", "count": 1}])

    def test_receiver_rejects_partial_duplicate_link_and_unexpected_members(self):
        expected = "assistant/manifest.json"
        for i, (names, link) in enumerate((([expected], False), ([expected, expected], False),
                                          ([expected], True), (["../escaped"], False))):
            archive = self.root / f"{i}.tar"
            with tarfile.open(archive, "w") as tar:
                for name in names:
                    info = tarfile.TarInfo(name)
                    if link:
                        info.type = tarfile.SYMTYPE
                        info.linkname = "../escaped"
                    else:
                        info.size = 1
                    tar.addfile(info, io.BytesIO(b"x"))
            with self.subTest(names=names, link=link), self.assertRaises(ValueError):
                unpack(archive, self.root / str(i))
        self.assertFalse((self.root / "escaped").exists())

    def test_quarantined_profile_and_main_store_do_not_feed_a_new_turn(self):
        remember(self.db, scope="fixture", kind="confirmed.preference", key="topic",
                 value="obsolete", source="synthetic", now=1)
        self.assertTrue(packet(self.db, scope="fixture", topic="topic", now=100)["entries"])
        bundle, quarantine = self.root / "profile-backup", self.root / "profile-restore"
        snapshot(self.path, bundle, store="profile", revision="a" * 40)
        restore(bundle, quarantine)
        with closing(connect(quarantine / "profile.sqlite3")) as profiles:
            self.assertEqual(packet(profiles, scope="fixture", topic="topic", now=100),
                             {"entries": [], "omitted": 0, "recovery_hold": True})
        restored = self.open_restore(self.snapshot("main"))
        self.assertEqual(prepare(restored, self.db, scope="fixture", topic="topic", query="hello", now=260),
                         {"status": "recovery_hold"})

