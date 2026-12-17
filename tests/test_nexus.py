"""Run the integration suite with genesis-nexus 0.1.0 on PYTHONPATH."""
import importlib.util
import os
from pathlib import Path
import signal
from contextlib import closing
import sqlite3
import tempfile
import unittest

from genesis_pulse.nexus import NexusTarget


@unittest.skipUnless(importlib.util.find_spec("genesis_nexus"), "optional genesis-nexus")
class Review(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 100
        self.allowed = True
        self.open_host()
        n = self.n
        n.register("maker", ["create", "review"], verified=True)
        n.register("reader", ["review"], verified=True)
        n.plan([dict(id="draft", capability="create", criteria="quote")])
        n.finish(n.claim("draft", "maker"), {"price": 24})
        self.event = self.host.submission("draft")
        self.key = self.p.ingest(self.event)
        self.now += 900
        self.p.tick({self.key: self.host.view(self.event)})
        self.assertEqual(self.p.pending(), [self.key])
        self.calls = []

    def open_host(self):
        from genesis_nexus import Nexus
        from genesis_pulse import Pulse
        clock = lambda: self.now
        self.p = Pulse(self.root/"pulse", "lab", clock=clock)
        self.n = Nexus(self.root/"nexus", "lab", clock=clock)
        self.host = NexusTarget(self.p, self.n, source="ledger", epoch="first",
                                reviewer="reader", permitted=lambda: self.allowed,
                                exclusive=True)

    def count(self, kind, task="draft"):
        return sum(e["kind"] == kind and e["task"] == task for e in self.n.history())

    def worker(self, result):
        self.calls.append(result)
        return result["price"] == 24

    def assign(self):
        self.assertEqual(self.host.dispatch(self.key)["state"], "acknowledged")
        ticket = self.host.claim(self.key)
        self.assertEqual(self.count("review.started"), 0)
        return ticket

    def test_review(self):
        ticket = self.assign()
        self.assertEqual(self.host.run(self.key, ticket, self.worker)["state"], "completed")
        self.assertEqual(self.n.status("draft")["state"], "accepted")
        self.assertEqual(self.n.status(ticket["task"])["state"], "accepted")
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.calls, [{"price": 24}])
        self.assertEqual(self.count("review.started"), 1)
        self.assertEqual(self.count("review"), 1)

    def test_reject(self):
        ticket = self.assign()
        self.assertEqual(self.host.run(self.key, ticket, lambda _: False)["state"], "completed")
        self.assertEqual(self.n.status("draft")["revision"], 2)
        self.assertEqual(self.count("review"), 1)

    def test_producer_and_nonexclusive(self):
        with self.assertRaisesRegex(ValueError, "exclusive"):
            NexusTarget(self.p, self.n, source="ledger", epoch="first", reviewer="reader",
                        permitted=lambda: True)
        self.host.reviewer = "maker"
        self.host.dispatch(self.key)
        self.assertEqual(self.count("plan", "pulse-" + self.key), 0)

    def test_assignment_modified(self):
        ticket = self.assign()
        self.n.change(ticket["task"], {"candidate": "different"})
        self.assertEqual(self.host.lookup(self.key, self.event), "conflict")
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.calls, [])

    def test_locked_missing_and_wrong_ledger(self):
        self.assign()
        db = sqlite3.connect(self.n.path)
        try:
            db.execute("BEGIN EXCLUSIVE")
            self.assertIsNone(self.host.view(self.event))
            self.assertEqual(self.host.lookup(self.key, self.event), "unknown")
            db.rollback()
            db.execute("UPDATE metadata SET project='other'")
            db.commit()
            self.assertEqual(self.host.lookup(self.key, self.event), "conflict")
        finally:
            db.close()
        self.n.path.rename(self.root/"moved")
        self.assertEqual(self.host.lookup(self.key, self.event), "unknown")
        self.assertFalse(self.n.path.exists())

    def test_gap(self):
        with closing(sqlite3.connect(self.n.path)) as db, db:
            db.execute("DELETE FROM events WHERE seq=2")
        self.assertIsNone(self.host.view(self.event))
        self.host.dispatch(self.key)
        self.assertEqual(self.count("plan", "pulse-" + self.key), 0)

    def test_read_only_snapshot(self):
        ticket = self.assign()
        self.now += 61
        before = self.n.path.read_bytes()
        self.assertEqual(self.host.view(self.event)["state"], "waiting")
        self.assertEqual(self.host.lookup(self.key, self.event), "acknowledged")
        self.assertEqual(self.n.path.read_bytes(), before)
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.count("review.started"), 0)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_bad_ticket(self):
        ticket = self.assign()
        with self.assertRaises(ValueError):
            self.host.run(self.key, dict(ticket, epoch=True), self.worker)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.count("review.started"), 0)

    def test_revoked_before_entry(self):
        ticket = self.assign()
        self.allowed = False
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_stop(self):
        ticket = self.assign()
        self.p.control("stop")
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_revoked_in_worker(self):
        ticket = self.assign()
        def revoke(result):
            self.allowed = False
            return self.worker(result)
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, revoke)
        self.assertEqual(self.count("review.started"), 1)
        self.assertEqual(self.count("review"), 0)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_revision_changes_before_decision(self):
        ticket = self.assign()
        def change(result):
            self.n.change("draft", {"price": 25})
            return self.worker(result)
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, change)
        self.assertEqual(self.count("review"), 0)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def crash(self, method, after):
        pid = os.fork()
        if pid == 0:
            try:
                self.open_host()
                target = self.host if method == "_decide" else self.n
                original = getattr(target, method)
                def intercept(*args, **kw):
                    if after:
                        original(*args, **kw)
                    os.kill(os.getpid(), signal.SIGKILL)
                setattr(target, method, intercept)
                self.host.run(self.key, self.assign(), self.worker)
            finally:
                os._exit(3)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL)
        self.open_host()

    def test_intent_only(self):
        self.crash("plan", False)
        self.assertEqual(self.p.reconcile(self.key, self.host)["state"], "unknown")
        self.assertNotIn(self.key, self.p.pending())
        self.assertEqual(self.count("plan", "pulse-" + self.key), 0)

    def test_lost_response(self):
        self.crash("plan", True)
        self.assertEqual(self.p.reconcile(self.key, self.host)["state"], "acknowledged")
        self.assertEqual(self.count("plan", "pulse-" + self.key), 1)
        self.assertEqual(self.count("review.started"), 0)
        ticket = self.host.claim(self.key)
        self.assertEqual(self.host.run(self.key, ticket, self.worker)["state"], "completed")
        self.assertEqual(self.count("review"), 1)

    def test_kill_after_claim(self):
        self.crash("claim", True)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")
        self.assertEqual(self.count("review.started"), 0)

    def test_kill_after_start(self):
        self.crash("_decide", False)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")
        self.assertEqual(self.count("review.started"), 1)
        self.assertEqual(self.count("review"), 0)
        self.assertEqual(self.n.status("pulse-" + self.key)["state"], "cancelled")

    def test_kill_after_decision(self):
        self.crash("_decide", True)
        self.assertEqual(self.host.recover(self.key)["state"], "completed")
        self.assertEqual(self.count("review.started"), 1)
        self.assertEqual(self.count("review"), 1)
        self.assertEqual(self.n.status("pulse-" + self.key)["state"], "cancelled")

    def test_external_entry_at_boundary(self):
        # A separately authenticated host entry for a second submission.
        with self.p.gate():
            self.n.change("draft", {"price": 29})
            self.n.finish(self.n.claim("draft", "maker"), {"price": 29})
            event = self.host.submission("draft")
            key = self.p.ingest(event)
            self.now += 900
            with self.n.tx() as db:
                self.n.event(db, "review.started", "draft", {"revision": 2, "owner": "reader"})
            view = self.host.view(event)
            self.assertEqual(view["started"], self.now)
            self.p.tick({key: view})
            self.assertEqual(self.p.explain(key)["decision"], "CLOSE")
            self.assertEqual(self.p.pending(), [])
            self.assertEqual(self.count("plan", "pulse-" + key), 0)

    def test_fractional_time(self):
        self.now += 0.25
        self.n.change("draft", {"price": 28})
        self.n.finish(self.n.claim("draft", "maker"), {"price": 28})
        event = self.host.submission("draft")
        self.assertEqual(event["at"], 1001)
        key = self.p.ingest(event)
        self.now += 900
        self.p.tick({key: self.host.view(event)})
        self.assertNotIn(key, self.p.pending())
        self.now += 1
        self.p.tick({key: self.host.view(event)})
        self.assertEqual(self.host.dispatch(key)["state"], "acknowledged")

    def test_wall_clock(self):
        from genesis_nexus import Nexus
        from genesis_pulse import Pulse, policy
        import time
        p = Pulse(self.root/"wall-p", "lab")
        p.configure(policy(version=2, delay=1))
        n = Nexus(self.root/"wall-n", "lab")
        h = NexusTarget(p, n, source="ledger", epoch="first", reviewer="reader",
                        permitted=lambda: True, exclusive=True)
        n.register("maker", ["create"], verified=True)
        n.register("reader", ["review"], verified=True)
        n.plan([dict(id="draft", capability="create", criteria="quote")])
        n.finish(n.claim("draft", "maker"), {"price": 24})
        event = h.submission("draft")
        key = p.ingest(event)
        time.sleep(max(0, event["at"] + 1.05 - time.time()))
        p.tick({key: h.view(event)})
        self.assertEqual(h.dispatch(key)["state"], "acknowledged")
        self.assertEqual(h.run(key, h.claim(key), self.worker)["state"], "completed")

    def test_stale_before_dispatch(self):
        self.n.change("draft", {"price": 29})
        self.assertNotEqual(self.host.dispatch(self.key)["state"], "acknowledged")
        self.assertEqual(self.count("plan", "pulse-" + self.key), 0)

    def test_external_decision_after_entry(self):
        ticket = self.assign()
        def concurrent(result):
            self.n.review("draft", 1, True, "elsewhere")
            return self.worker(result)
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, concurrent)
        self.assertEqual(self.count("review"), 1)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_modified_policy_and_budget(self):
        from genesis_pulse import policy
        ticket = self.assign()
        self.p.configure(policy(version=2, budget=0))
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.count("review.started"), 0)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_kill_after_verdict_receipt(self):
        self.crash("finish", True)
        with self.assertRaises(ValueError):
            self.host.submission("pulse-" + self.key)
        self.assertEqual(self.host.recover(self.key)["state"], "completed")
        self.assertEqual(self.count("review.started"), 1)
        self.assertEqual(self.count("review"), 1)
        self.assertEqual(self.n.status("pulse-" + self.key)["state"], "cancelled")

    def test_conflicting_initial_plan(self):
        spec = self.host._plan(self.key, self.event)
        spec["budget"] = 2
        self.n.plan([spec])
        self.host.dispatch(self.key)
        self.assertEqual(self.p.reconcile(self.key, self.host)["state"], "conflict")
        self.assertEqual(self.count("plan", spec["id"]), 1)
        self.assertEqual(self.host.recover(self.key)["state"], "conflict")
        self.assertEqual(self.n.status(spec["id"])["state"], "pending")

    def test_revoked_nexus_capability(self):
        ticket = self.assign()
        self.n.register("reader", [], verified=False)
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_cross_generation(self):
        self.assign()
        self.host.epoch = "replacement"
        self.assertIsNone(self.host.view(self.event))
        self.assertEqual(self.host.lookup(self.key, self.event), "conflict")

    def test_pre_intent_kill(self):
        pid = os.fork()
        if pid == 0:
            try:
                self.open_host()
                self.host.permitted = lambda: os.kill(os.getpid(), signal.SIGKILL)
                self.host.dispatch(self.key)
            finally:
                os._exit(3)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL)
        self.open_host()
        self.assertEqual(self.count("plan", "pulse-" + self.key), 0)
        self.assertEqual(self.p.pending(), [self.key])
        self.assertEqual(self.host.dispatch(self.key)["state"], "acknowledged")

    def concurrent_control(self, operation):
        import multiprocessing
        from genesis_pulse import Pulse
        from genesis_nexus import Nexus
        ticket = self.assign()
        ctx = multiprocessing.get_context("fork")
        entered, done = ctx.Event(), ctx.Event()

        def compete():
            if not entered.wait(5):
                raise AssertionError("no callback")
            clock = lambda: self.now
            p = Pulse(self.root/"pulse", "lab", clock=clock)
            with p.gate():
                n = Nexus(self.root/"nexus", "lab", clock=clock)
                host = NexusTarget(p, n, source="ledger", epoch="first", reviewer="reader",
                                   permitted=lambda: True, exclusive=True)
            with self.assertRaisesRegex(ValueError, "wrong request phase"):
                host.run(self.key, ticket, lambda _: self.fail("duplicate callback"))
            with p.gate():
                if operation == "stop":
                    p.control("stop")
                else:
                    n.cancel(ticket["task"])
            done.set()

        def check(result):
            entered.set()
            self.assertTrue(done.wait(3), "control blocked by callback")
            return self.worker(result)

        process = ctx.Process(target=compete)
        process.start()
        try:
            with self.assertRaises(ValueError):
                self.host.run(self.key, ticket, check)
        finally:
            process.join(6)
            if process.is_alive():
                process.kill()
                process.join()
        self.assertEqual(process.exitcode, 0)
        self.assertEqual(self.count("review"), 0)
        self.assertEqual(self.count("review.started"), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_process_stop(self):
        self.concurrent_control("stop")

    def test_process_cancel(self):
        self.concurrent_control("cancel")

    def test_delayed_entry(self):
        self.host.dispatch(self.key)
        self.now += 60
        ticket = self.host.claim(self.key)
        self.host.run(self.key, ticket, self.worker)
        self.open_host()
        self.assertEqual(self.p.explain(self.key)["overdue"], 60)

    def test_lease_at_decision(self):
        from genesis_nexus import Nexus
        from unittest.mock import patch
        ticket = self.assign()
        original = Nexus.review

        def delayed(n, *args, **kwargs):
            self.now += 60
            original(n, *args, **kwargs)

        with patch.object(Nexus, "review", delayed), self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.count("review"), 0)
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")

    def test_enclosing_gate(self):
        ticket = self.assign()
        with self.p.gate(), self.assertRaisesRegex(ValueError, "outside"):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.count("review.started"), 0)

    def test_lease_expires_during_reconcile(self):
        ticket = self.assign()
        reconcile = self.p.reconcile
        def delayed(*args):
            state = reconcile(*args)
            self.now += 60
            return state
        self.p.reconcile = delayed
        with self.assertRaises(ValueError):
            self.host.run(self.key, ticket, self.worker)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.host.recover(self.key)["state"], "cancelled")
