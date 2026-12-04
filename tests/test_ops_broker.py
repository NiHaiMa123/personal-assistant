import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant_cli import ops_broker, owner_mcp_server, qq_chat


class FakeCompleted:
    def __init__(self, rc=0, stdout=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = ""


class OpsBrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "pa-ops"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.unit_states = {
            "pa-qq.service": "active",
            "pa-qq-chat.service": "active",
            "pa-owner-agent.service": "active",
            "pa-qq-delivery.service": "active",
            "pa-ops-broker.service": "active",
            "pa-owner-schedule.timer": "active",
            "pa-night-1204-phase3-worker.service": "active",
            "pa-night-1204-phase3-monitor.service": "active",
        }

        def fake_runner(cmd, **kwargs):
            if cmd[:2] == ["systemctl", "is-active"]:
                st = self.unit_states.get(cmd[2], "inactive")
                return FakeCompleted(0 if st == "active" else 3, st + "\n")
            if cmd[:2] == ["systemctl", "stop"]:
                self.unit_states[cmd[2]] = "inactive"
                return FakeCompleted(0, "")
            if cmd[:2] in (["systemctl", "start"], ["systemctl", "restart"]):
                self.unit_states[cmd[2]] = "active"
                return FakeCompleted(0, "")
            return FakeCompleted(1, "")

        self.progress = self.root / "progress.txt"
        self.progress.write_text("2026-12-04 15:00 CST step1 ok\n", encoding="utf-8")
        self.incident = self.root / "incident"
        self.incident.write_text('{"reason":"rate_limit"}\n', encoding="utf-8")
        (self.state_dir / "jobs.json").write_text(json.dumps({
            "jobs": {
                "phase3": {
                    "description": "Phase 3 Goal",
                    "unit": "pa-night-1204-phase3-worker.service",
                    "monitor_unit": "pa-night-1204-phase3-monitor.service",
                    "progress_file": str(self.progress),
                    "incident_file": str(self.incident),
                }
            }
        }), encoding="utf-8")
        self.broker = ops_broker.OpsBroker(self.state_dir, runner=fake_runner)

    def tearDown(self):
        self.tmp.cleanup()

    def test_host_health_jobs_and_policy_validation(self):
        health = self.broker.handle({"action": "host_health"})
        self.assertEqual(health["status"], "ok")
        self.assertIn("swap_used_mib", health["memory"])
        self.assertEqual(health["units"]["pa-qq.service"], "active")

        listed = self.broker.handle({"action": "jobs_list"})
        self.assertEqual(listed["jobs"][0]["job_id"], "phase3")
        self.assertIn("step1 ok", listed["jobs"][0]["progress_tail"])

        paused = self.broker.handle({"action": "job_control", "job_id": "phase3", "control": "pause"})
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(self.unit_states["pa-night-1204-phase3-worker.service"], "inactive")

        resumed = self.broker.handle({"action": "job_control", "job_id": "phase3", "control": "resume"})
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(self.unit_states["pa-night-1204-phase3-worker.service"], "active")
        self.assertFalse(self.incident.exists())

        updated_mon = self.broker.handle({
            "action": "job_control",
            "job_id": "phase3",
            "control": "update_monitor_policy",
            "updates": {"swap_fault_mib": 320, "qq_grace_seconds": 240},
        })
        self.assertEqual(updated_mon["policy"]["swap_fault_mib"], 320)

        pol = self.broker.handle({
            "action": "policy_set",
            "updates": {"digest_time": "09:15", "mute_until": {"watchers": 1800000000}},
        })
        self.assertEqual(pol["policy"]["digest_time"], "09:15")
        self.assertEqual(pol["policy"]["mute_until"]["watchers"], 1800000000)

        with self.assertRaises(ValueError):
            self.broker.handle({"action": "policy_set", "updates": {"digest_time": "25:99"}})
        with self.assertRaises(ValueError):
            self.broker.handle({"action": "policy_set", "updates": {"shell_cmd": "rm -rf /"}})

    def test_socket_peercred_enforcement(self):
        sock_path = str(self.root / "ops.sock")
        with socketserver.ThreadingUnixStreamServer(sock_path, ops_broker.Handler) as srv:
            srv.broker = self.broker
            srv.allowed_uids = {os.geteuid() + 99999}
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                forbidden = ops_broker.exchange_broker(sock_path, {"action": "host_health"})
                self.assertEqual(forbidden["status"], "forbidden")
                srv.allowed_uids = {os.geteuid()}
                ok = ops_broker.exchange_broker(sock_path, {"action": "host_health"})
                self.assertEqual(ok["status"], "ok")
            finally:
                srv.shutdown()
                t.join(timeout=2)

    def test_qq_chat_unlocks_profile_write_project_control_and_broker_tools(self):
        sock_path = str(self.root / "ops.sock")
        with socketserver.ThreadingUnixStreamServer(sock_path, ops_broker.Handler) as srv:
            srv.broker = self.broker
            srv.allowed_uids = {os.geteuid()}
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            old_sock = os.environ.get("PA_OPS_BROKER_SOCKET")
            old_pc_root = os.environ.get("PA_PROJECT_CONTROL_ROOT")
            os.environ["PA_OPS_BROKER_SOCKET"] = sock_path
            pc_root = self.root / "pc"
            pc_root.mkdir()
            (pc_root / "status.json").write_text(json.dumps({"observed": 100, "state": "running"}), encoding="utf-8")
            os.environ["PA_PROJECT_CONTROL_ROOT"] = str(pc_root)
            try:
                conv = qq_chat.Conversation("/bin/false", str(self.root / "pub.sqlite"))
                conv.profile_db = str(self.root / "profile.sqlite3")
                session = "b" * 64

                saved = json.loads(conv.tool(session, "profile", json.dumps({
                    "action": "set", "topic": "早报风格", "attribute": "preference", "value": "先看重点"
                })))
                self.assertEqual(saved["status"], "saved")
                queried = json.loads(conv.tool(session, "profile", json.dumps({"action": "query", "topic": "早报"})))
                self.assertEqual(queried["entries"][0]["value"], "先看重点")
                forgot = json.loads(conv.tool(session, "profile", json.dumps({"action": "forget", "topic": "早报风格"})))
                self.assertGreaterEqual(forgot["deleted_versions"], 1)
                queried_after = json.loads(conv.tool(session, "profile", json.dumps({"action": "query", "topic": "早报"})))
                self.assertEqual(queried_after["entries"], [])

                pc_reply = json.loads(conv.tool(session, "project-control", json.dumps({"action": "pause"})))
                self.assertEqual(pc_reply["action"], "pause")

                host = json.loads(conv.tool(session, "host", ""))
                self.assertEqual(host["status"], "ok")
                jobs = json.loads(conv.tool(session, "jobs", json.dumps({"action": "list"})))
                self.assertEqual(jobs["jobs"][0]["job_id"], "phase3")
                pol = json.loads(conv.tool(session, "policy", json.dumps({"action": "set", "digest_time": "09:30"})))
                self.assertEqual(pol["policy"]["digest_time"], "09:30")

                tool_names = {name for name, _, _ in owner_mcp_server.TOOLS}
                self.assertTrue({"host", "jobs", "policy"}.issubset(tool_names))
            finally:
                if old_sock is None:
                    os.environ.pop("PA_OPS_BROKER_SOCKET", None)
                else:
                    os.environ["PA_OPS_BROKER_SOCKET"] = old_sock
                if old_pc_root is None:
                    os.environ.pop("PA_PROJECT_CONTROL_ROOT", None)
                else:
                    os.environ["PA_PROJECT_CONTROL_ROOT"] = old_pc_root
                srv.shutdown()
                t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
