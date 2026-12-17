import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.db = self.cwd / "pulse.sqlite3"
        self.env = dict(os.environ, PYTHONPATH=str(ROOT))

    def run_cli(self, *args, code=0, project="example", mode="active", stdin=None):
        process = subprocess.run(
            [
                sys.executable, "-B", "-m", "genesis_pulse",
                "--db", str(self.db), "--project", project, "--mode", mode, *args,
            ],
            cwd=self.cwd,
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(process.returncode, code, process.stdout + process.stderr)
        if code:
            self.assertEqual(process.stdout, "")
            self.assertNotIn("Traceback", process.stderr)
            return process.stderr
        self.assertEqual(process.stderr, "")
        return json.loads(process.stdout)

    def scheduled(self, due, *, mode="active"):
        event = {
            "project": "example", "source": "test", "epoch": "one", "seq": 1,
            "event_id": "scheduled-1", "task": "reminder", "revision": 1,
            "kind": "scheduled", "at": due - 10, "payload": {"due": due},
        }
        return self.run_cli("ingest", "-", mode=mode, stdin=json.dumps(event))["key"]

    def test_ingest_tick_and_explain_across_processes(self):
        due = int(time.time()) - 10
        key = self.scheduled(due)
        self.assertEqual(self.scheduled(due), key)
        self.assertEqual(self.run_cli("status")["next_at"], due)
        result, = self.run_cli("tick")
        self.assertEqual((result["key"], result["decision"]), (key, "REQUEST"))
        status = self.run_cli("status")
        self.assertEqual(status["pending"], 1)
        self.assertEqual(status["budget_used"], 1)
        explained = self.run_cli("explain", key)
        self.assertEqual(explained["event"]["task"], "reminder")
        self.assertEqual(explained["decision"], "REQUEST")
        self.assertEqual(explained["policy"]["version"], 1)
        self.assertTrue(explained["history"])
        self.assertEqual(self.run_cli("tick"), [])
        self.assertEqual(self.run_cli("status")["pending"], 1)
        self.run_cli("status", project="other", code=1)
        self.run_cli("status", mode="shadow", code=1)

    def test_simulate_injected_clock_and_read_only_ledger(self):
        due = int(time.time()) + 3600
        key = self.scheduled(due)
        before = self.db.read_bytes()
        waiting, = self.run_cli("simulate", "--now", str(due - 1))
        self.assertEqual((waiting["key"], waiting["decision"]), (key, "WAIT"))
        ready, = self.run_cli("simulate", "--now", str(due), "--views", "{}")
        self.assertEqual((ready["key"], ready["decision"]), (key, "REQUEST"))
        self.assertEqual(self.run_cli("status")["pending"], 0)
        self.assertEqual(self.run_cli("status")["budget_used"], 0)
        self.assertEqual(self.db.read_bytes(), before)
        self.run_cli("tick", "--now", str(due), code=2)
        self.run_cli("simulate", "--now", "-1", code=2)

    def test_read_only_commands_reject_missing_ledger(self):
        self.run_cli("status", code=1)
        self.run_cli("explain", "0" * 64, code=1)
        self.run_cli("simulate", "--now", "0", code=1)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_shadow_does_not_record_pending_requests(self):
        key = self.scheduled(int(time.time()) - 10, mode="shadow")
        result, = self.run_cli("tick", mode="shadow")
        self.assertEqual((result["key"], result["decision"]), (key, "REQUEST"))
        status = self.run_cli("status", mode="shadow")
        self.assertEqual(status["mode"], "shadow")
        self.assertEqual(status["pending"], 0)
        self.assertEqual(status["budget_used"], 0)
        self.run_cli("tick", mode="active", code=1)

    def test_configure_and_control_commands(self):
        policy = {
            "version": 2, "delay": 900, "threshold_pct": 10, "budget": 5,
            "window_start": 0, "window_end": 1440, "timezone": "UTC",
            "max_age": 86400, "allowed": True, "requires_gpu": False,
        }
        self.scheduled(int(time.time()) - 10)
        configured = self.run_cli("configure", json.dumps(policy))
        self.assertEqual(configured["budget"], 5)
        self.run_cli("configure", json.dumps(policy), code=1)
        self.run_cli("pause")
        self.assertEqual(self.run_cli("status")["pending"], 0)
        self.run_cli("tick")
        self.assertEqual(self.run_cli("status")["budget_used"], 0)
        self.run_cli("resume")
        self.run_cli("tick")
        self.assertEqual(self.run_cli("status")["pending"], 1)
        self.run_cli("disable")
        self.assertEqual(self.run_cli("status")["pending"], 0)
        self.run_cli("resume", code=1)

    def test_stop_suppresses_pending_and_is_persistent(self):
        self.scheduled(int(time.time()) - 10)
        self.run_cli("tick")
        self.run_cli("stop")
        self.assertEqual(self.run_cli("status")["pending"], 0)
        self.run_cli("resume", code=1)

    def test_malformed_json_is_rejected_before_opening_ledger(self):
        for data in ('{"task":"a","task":"b"}', '{"size":NaN}', '{"size":1e999}', '[]'):
            with self.subTest(data=data):
                self.run_cli("ingest", data, code=2)
        self.run_cli("tick", "--views", '{"a":{"gap":true,"gap":false}}', code=2)
        self.run_cli("status", "--now", "1", code=2)
        self.run_cli("dispatch", "untrusted", code=2)
        self.assertEqual(list(self.cwd.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
