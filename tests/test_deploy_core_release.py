import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from deploy.check_stage_manifest import REQUIRED_CORE, ManifestError, validate

ROOT = Path(__file__).resolve().parents[1]


def write_required(root):
    for path in REQUIRED_CORE:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("" if not path.endswith(".py") else "", encoding="utf-8")


def write_manifest(root, entries):
    path = root / "deploy/stage-files.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(entries) + "\n", encoding="utf-8")


class StageManifestTests(unittest.TestCase):
    def test_current_manifest_is_complete_for_the_core_release(self):
        entries = validate(ROOT)
        self.assertIn("deploy/deploy-core-release.sh", entries)
        self.assertIn("deploy/check_stage_manifest.py", entries)
        self.assertIn("deploy/systemd/pa-qq-delivery.service", entries)
        self.assertIn("assistant_cli/bilibili_caption_queue.py", entries)
        self.assertIn("tests/test_deploy_core_release.py", entries)

    def test_manifest_rejects_unstaged_local_imports(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_required(root)
            user = root / "assistant_cli/uses_helper.py"
            user.write_text("from assistant_cli import helper\n", encoding="utf-8")
            helper = root / "assistant_cli/helper.py"
            helper.write_text("", encoding="utf-8")
            entries = sorted(REQUIRED_CORE | {"assistant_cli/uses_helper.py"})
            write_manifest(root, entries)
            with self.assertRaisesRegex(ManifestError, "requires unstaged assistant_cli/helper.py"):
                validate(root)
            entries.append("assistant_cli/helper.py")
            write_manifest(root, entries)
            self.assertIn("assistant_cli/helper.py", validate(root))

    def test_manifest_rejects_missing_imported_module(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_required(root)
            user = root / "assistant_cli/uses_helper.py"
            user.write_text("import assistant_cli.helper\n", encoding="utf-8")
            write_manifest(root, sorted(REQUIRED_CORE | {"assistant_cli/uses_helper.py"}))
            with self.assertRaisesRegex(ManifestError, "does not resolve"):
                validate(root)


class CoreReleaseScriptShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = ROOT / "deploy/deploy-core-release.sh"
        cls.text = cls.script.read_text(encoding="utf-8")

    def test_script_is_executable_shell_with_dry_run_and_rollback_modes(self):
        self.assertTrue(self.script.stat().st_mode & 0o111)
        self.assertIn("--dry-run", self.text)
        self.assertIn("--rollback", self.text)
        self.assertIn("previous-sha", self.text)
        result = subprocess.run(["bash", "-n", str(self.script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_script_deploys_one_commit_to_all_core_services(self):
        for fragment in (
            "git archive --format=tar",
            "python3 -m unittest discover -s tests -q",
            "/opt/pa-core-releases/$target",
            "pa-owner-agent.service",
            "pa-qq-chat.service",
            "pa-qq-delivery.service",
            "pa-ops-broker.service",
            "pa-owner-schedule.service",
            "pa-qq-task-remind.service",
            "pa-qq-follow-send.service",
            "pa-bilibili-caption-review.service",
            "vendor=${vendor_bin%/bin/devin}",
            'test -x "$vendor/bin/devin"',
            "/run/pa-owner-agent/vendor/bin/devin",
            "pa-qq-history-review.service",
            "--no-gateway",
            "prepare_qq_entry.py",
            "QQ gateway connected",
        ):
            self.assertIn(fragment, self.text)

    def test_script_cleans_only_the_named_temporary_overlays_and_stray_file(self):
        for name in (
            "95-public-tools-1203.conf",
            "96-qq-subtitle-entry.conf",
            "97-round-control-1203.conf",
            "99-follow-release.conf",
            "99-memory-release.conf",
            "ledger.sqlite?mode=ro",
            "pa-history-fixture-b5a8cbfbc3b7.service",
        ):
            self.assertIn(name, self.text)
        for protected in (
            "pa-night-1204-monitor.service",
            "pa-night-1204-alert.service",
            "pa-night-1204-alert.timer",
        ):
            self.assertNotIn(protected, self.text)

    def test_script_makes_immutable_release_readable_to_service_accounts(self):
        self.assertIn('chmod -R u=rwX,go=rX "$release"', self.text)
        self.assertIn('-u pa-owner-agent test -r "$release/assistant_cli/agent_runtime.py"', self.text)
        self.assertIn('-u pa-brain test -r "$release/assistant_cli/qq_chat.py"', self.text)
        self.assertIn('-u pa-qq test -r "$release/assistant_cli/qq_delivery.py"', self.text)
        self.assertIn('reset-failed pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service pa-qq.service', self.text)

    def test_script_preserves_private_state_and_credentials(self):
        self.assertIn("would not modify /var/lib/pa-* databases, credentials, owner bindings, or timers", self.text)
        self.assertNotIn("rm -rf /var/lib/pa-", self.text)
        self.assertNotIn("/etc/pa-qq/credentials.json\"", self.text.replace("LoadCredential", ""))


if __name__ == "__main__":
    unittest.main()
