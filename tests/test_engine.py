"""State transitions on isolated, synthetic ledgers."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from genesis_pulse import Pulse, policy


def event(i=1, kind="submitted", **changes):
    payload = {"due": 1000} if kind == "scheduled" else {"digest": "a"*64}
    return dict(dict(project="P", source="S", epoch="A", seq=i, event_id=f"e{i}",
                     task="T", revision=i, at=100, kind=kind, payload=payload), **changes)


def view(now=1000, **changes):
    return dict(dict(epoch="A", position=1, through=now, as_of=now, state="waiting",
                     revision=1, digest="a"*64), **changes)


class Engine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name)/"ledger"
        self.now = 1000
        self.p = self.open()
        self.target = Mock()
        self.target.submit.return_value = "acknowledged"

    def open(self, **opts):
        return Pulse(self.db, "P", clock=lambda: self.now, **opts)

    def request(self):
        k = self.p.ingest(event())
        self.assertEqual(self.p.tick({k: view()})[0]["decision"], "REQUEST")
        return k

    def test_uncertain(self):
        k = self.request()
        self.target.submit.side_effect = TimeoutError
        self.assertEqual(self.p.dispatch(k, view(), self.target)["state"], "unknown")
        p = self.open()
        p.tick({k: view()})
        p.dispatch(k, view(), self.target)
        self.target.submit.assert_called_once_with(k, event())
        self.target.lookup.return_value = "acknowledged"
        self.assertEqual(p.reconcile(k, self.target)["state"], "acknowledged")
        self.assertTrue(p.authorize(k, view()))
        self.assertFalse(p.authorize(k, view(state="started", started=1000)))
        p.control("stop")
        self.assertFalse(p.authorize(k, view()))
        self.target.lookup.return_value = "completed"
        self.assertEqual(p.reconcile(k, self.target)["state"], "completed")

    def test_committed_before_submit(self):
        k = self.request()
        def crash(key, e):
            self.assertEqual(self.open().explain(key)["state"], "sending")
            self.assertTrue(self.p.authorize(key, view()))
            with closing(sqlite3.connect(self.db, timeout=0)) as c, c:
                c.execute("BEGIN IMMEDIATE")
            raise SystemExit
        self.target.submit.side_effect = crash
        with self.assertRaises(SystemExit):
            self.p.dispatch(k, view(), self.target)
        p = self.open()
        self.assertFalse(p.authorize(k, view()))
        self.assertEqual(p.dispatch(k, view(), self.target)["state"], "sending")
        self.target.lookup.return_value = "unknown"
        self.assertEqual(p.reconcile(k, self.target)["state"], "unknown")
        p.tick({k: view()})
        self.assertEqual(p.pending(), [])
        self.target.submit.assert_called_once()

    def test_revocations(self):
        k = self.request()
        self.p.control("pause")
        self.assertFalse(self.p.pending())
        self.p.control("resume")
        self.p.dispatch(k, view(), self.target)
        self.p.tick({k: view()})
        self.assertEqual(self.p.pending(), [k])
        self.p.configure(policy(version=2, allowed=False))
        self.assertFalse(self.p.pending())
        self.p.dispatch(k, view(), self.target)
        self.p.configure(policy(version=3))
        self.p.tick({k: view()})
        self.p.dispatch(k, view(gap=True), self.target)
        self.assertFalse(self.p.pending())
        self.target.submit.assert_not_called()
        self.assertEqual(self.p.status()["budget_used"], 1)
        with self.assertRaises(ValueError):
            self.p.configure(policy(version=2))
        with self.assertRaises(ValueError):
            self.p.configure(policy(version=3, budget=10))

    def test_epoch_replay_and_identity(self):
        k = self.request()
        with self.assertRaises(ValueError):
            self.p.ingest_many([event(2), event(at=101)])
        self.assertEqual(self.p.pending(), [k])
        self.assertEqual(self.p.ingest(event(epoch="B")), k)
        self.p.dispatch(k, view(), self.target)
        self.target.submit.assert_not_called()
        self.p.tick({k: view(epoch="B")})
        self.assertEqual(self.p.pending(), [k])
        self.p.ingest(event())
        self.assertEqual(self.p.explain(k)["event"]["epoch"], "B")
        self.assertEqual(self.p.status()["budget_used"], 1)

    def test_supersession(self):
        k = self.request()
        self.p.ingest(event(2))
        self.p.dispatch(k, view(), self.target)
        self.target.submit.assert_not_called()
        self.assertEqual(self.p.explain(k)["reason"], "superseded")
        self.assertEqual(self.p.pending(), [])

    def test_clock_and_backoff(self):
        k = self.p.ingest(event())
        for delay in [60, 300, 900, 900]:
            self.assertEqual(self.p.tick()[0]["decision"], "UNKNOWN")
            self.assertEqual(self.p.status()["oldest_unknown"], 1000)
            self.assertEqual(self.p.status()["next_at"], self.now + delay)
            self.now += delay - 1
            self.assertEqual(self.p.tick(), [])
            self.now += 1
        self.now -= 1
        self.p.tick({k: view(self.now)})
        self.assertEqual(self.p.pending(), [k])
        self.now = 1000
        self.open().dispatch(k, view(), self.target)
        self.target.submit.assert_not_called()

    def test_schedule_and_simulation(self):
        self.now = 999
        k = self.p.ingest(event(kind="scheduled"))
        self.assertEqual(self.p.tick()[0]["decision"], "WAIT")
        self.now = 1000
        before = self.db.read_bytes()
        preview = self.open(readonly=True).simulate()
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.p.tick(), preview)
        self.assertEqual(self.open().pending(), [k])
        self.now += 86401
        self.assertEqual(self.p.tick()[0]["decision"], "EXPIRED")
        self.assertFalse(self.p.pending())

    def test_shadow(self):
        with self.assertRaises(ValueError):
            self.open(mode="shadow")
        with self.assertRaises(ValueError):
            Pulse(self.db, "Q")
        self.db = self.db.with_suffix(".shadow")
        self.p = self.open(mode="shadow")
        k = self.request()
        self.assertFalse(self.p.pending())
        self.p.dispatch(k, view(), self.target)
        self.p.reconcile(k, self.target)
        self.assertFalse(self.target.mock_calls)

    def test_idle(self):
        self.p.ingest(event(kind="scheduled"))
        self.p.tick()
        initial = self.db.stat()
        for _ in range(10):
            self.now += 10
            self.assertEqual(self.open().tick(), [])
        self.assertEqual(self.db.stat().st_mtime_ns, initial.st_mtime_ns)

    def test_one_occurrence(self):
        k = self.p.ingest(event(kind="scheduled"))
        self.p.tick()
        self.p.dispatch(k, None, self.target)
        with self.assertRaises(ValueError):
            self.open().ingest(event(2, kind="scheduled"))
        self.assertEqual(self.p.status()["budget_used"], 1)
        self.target.submit.assert_called_once()

    def test_coverage_progress(self):
        k = self.request()
        self.now += 20
        self.assertFalse(self.p.tick({k: view(self.now)}))
        self.assertEqual(self.p.status()["coverage"]["view"]["through"], self.now)
        self.p.tick({k: view(self.now+1)})
        self.assertEqual(self.p.status()["coverage"]["view"]["through"], self.now)
        self.assertEqual(self.p.status()["observed"]["view"]["through"], self.now+1)
        self.assertEqual(self.p.status()["blockers"], {"future_evidence": 1})
        self.assertNotIn("overdue", self.p.explain(k))

    def test_missed_once(self):
        self.now -= 1
        k = self.p.ingest(event(kind="scheduled"))
        self.p.tick()
        self.now += 3 * 86400
        self.open().tick()
        self.open().tick()
        self.assertEqual(self.p.status()["missed_checks"], 1)
        self.assertEqual(self.p.explain(k)["checked_at"], self.now)

    def test_future_event_revisited_at_source_time(self):
        k = self.p.ingest(event(kind="scheduled", at=1010, payload={"due":1010}))
        self.p.tick()
        self.assertEqual(self.p.status()["next_at"], 1010)
        self.now += 10
        self.p.tick()
        self.assertEqual(self.p.pending(), [k])

    def test_target_entry_metadata_is_optional_and_immutable(self):
        k = self.request()
        self.p.dispatch(k, view(), self.target)
        self.target.lookup.return_value = "started"
        self.target.started_at.side_effect = OSError
        self.assertEqual(self.p.reconcile(k, self.target)["state"], "started")
        self.target.started_at.side_effect = None
        self.target.started_at.return_value = 1001
        self.assertEqual(self.p.reconcile(k, self.target)["overdue"], 1)
        self.target.started_at.return_value = 1002
        self.assertEqual(self.p.reconcile(k, self.target)["state"], "conflict")
        self.assertEqual(self.p.explain(k)["started_at"], 1001)

    def test_gate_covers_submit_and_control(self):
        import fcntl

        k = self.request()
        entered = []
        def submit(key, e):
            if self.p.gate_held():
                with open(str(self.db) + ".lock", "ab") as contender:
                    try:
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        entered.append(key)
            return "acknowledged"
        self.target.submit.side_effect = submit
        self.p.dispatch(k, view(), self.target)
        self.assertEqual(entered, [k])
        self.assertFalse(self.p.gate_held())
        self.open().control("stop")
        self.assertFalse(self.p.authorize(k, view()))

    def test_lower_limit_blocks_worker_entry(self):
        k = self.request()
        self.p.dispatch(k, view(), self.target)
        self.assertTrue(self.p.authorize(k, view()))
        self.open().configure(policy(version=2, budget=0))
        self.assertFalse(self.p.authorize(k, view()))
        self.assertEqual(self.p.status()["budget_used"], 1)
