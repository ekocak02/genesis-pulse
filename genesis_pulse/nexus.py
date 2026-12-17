"""Trusted local review host for genesis-nexus 0.1.0. See docs/nexus.md."""
from contextlib import closing, contextmanager
from copy import copy
import hashlib
import json
import math
import sqlite3

from . import rules


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(candidate):
    return hashlib.sha256(_json(candidate).encode()).hexdigest()


def _task(db, name):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (name,)).fetchone()
    _require(row and row["version"] == 1, "missing or incompatible task")
    return row


def _events(db, task, kind):
    return db.execute("SELECT * FROM events WHERE task=? AND kind=? ORDER BY seq",
                      (task, kind)).fetchall()


class NexusTarget:
    """One trusted writer domain. The caller authenticates the reviewer."""

    def __init__(self, pulse, nexus, *, source, epoch, reviewer, permitted, exclusive=False):
        from genesis_nexus import __version__
        _require(__version__ == "0.1.0", "unsupported NEXUS version")
        _require(exclusive is True and pulse.mode == "active", "exclusive active host required")
        _require(nexus.project == pulse.project and callable(permitted), "invalid host binding")
        self.pulse, self.nexus = pulse, nexus
        self.source, self.epoch = source, epoch
        self.reviewer, self.permitted = reviewer, permitted
        self.identity = self._identity()

    def _identity(self):
        stat = self.nexus.path.stat()
        return stat.st_dev, stat.st_ino

    @contextmanager
    def _read(self):
        _require(self.identity == self._identity(), "ledger replaced")
        uri = self.nexus.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            meta, = db.execute("SELECT project, version, last FROM metadata")
            _require(tuple(meta[:2]) == (self.pulse.project, 1), "incompatible ledger")
            now = self.nexus.clock()
            _require(type(now) in (float, int) and 0 <= now <= 2**53, "invalid clock")
            _require(meta["last"] is not None and meta["last"] <= now, "clock regression")
            size, position, first, last, version, oldest = db.execute(
                "SELECT count(*), max(seq), min(seq), max(at), max(version), min(version) FROM events"
            ).fetchone()
            _require(first == 1 and position == size and last <= now and version == oldest == 1,
                     "unverified event coverage")
            yield db, math.floor(now), position

    def submission(self, task):
        """Read a real live submission. The NEXUS event sequence is the source position."""
        _require(type(task) is str and not task.startswith("pulse-"), "reserved task")
        with self._read() as (db, _, _):
            row = _task(db, task)
            _require(row["state"] == "submitted", "no submission")
            finish = _events(db, task, "finish")[-1]
            data = json.loads(finish["data"])
            _require(data["revision"] == row["revision"] and data["owner"] == row["owner"]
                     and _json(data["result"]) == row["result"], "inconsistent finish")
            event = dict(project=self.pulse.project, source=self.source, epoch=self.epoch,
                         seq=finish["seq"], event_id=f'finish-{finish["seq"]}', task=task,
                         revision=row["revision"], kind="submitted", at=math.ceil(finish["at"]),
                         payload={"digest": _digest(data["result"])})
            rules.validate_event(event)
            return event

    def _bind(self, key, event):
        rules.validate_event(event)
        _require(event["project"] == self.pulse.project and event["source"] == self.source
                 and event["epoch"] == self.epoch and event["kind"] == "submitted"
                 and not event["task"].startswith("pulse-") and key == rules.key(event), "foreign request")

    def _snapshot(self, db, event, now, position):
        self._bind(rules.key(event), event)
        row = _task(db, event["task"])
        finish, = [r for r in _events(db, event["task"], "finish") if r["seq"] == event["seq"]]
        data = json.loads(finish["data"])
        digest = _digest(data["result"])
        _require(event["at"] == math.ceil(finish["at"]) and event["revision"] == data["revision"]
                 and event["payload"]["digest"] == digest, "unbound candidate")
        starts = [r for r in _events(db, event["task"], "review.started")
                  if json.loads(r["data"])["revision"] == event["revision"]]
        state = {"submitted": "waiting", "accepted": "decided",
                 "cancelled": "cancelled"}.get(row["state"], "cancelled")
        view = dict(epoch=self.epoch, through=now, position=position, as_of=now,
                    revision=row["revision"], digest=digest, state=state)
        if row["revision"] == data["revision"] and state in ("waiting", "decided"):
            _require(row["owner"] == data["owner"] and row["result"] == _json(data["result"]),
                     "candidate mismatch")
        if starts:
            view["started"] = math.ceil(starts[0]["at"])
            if state == "waiting":
                view["state"] = "started"
        return view

    def view(self, event):
        try:
            with self._read() as (db, now, position):
                return self._snapshot(db, event, now, position)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
            return None

    def _plan(self, key, event):
        self._bind(key, event)
        return dict(id="pulse-" + key, capability="review", criteria="Review submitted candidate",
                    inputs=dict(schema=1, request=key, submission=event, reviewer=self.reviewer),
                    depends=[], independent=True, max_attempts=1, budget=1)

    def _inspect(self, db, key, event):
        spec = self._plan(key, event)
        name = spec["id"]
        plans = _events(db, name, "plan")
        if not plans:
            return "unknown"
        row = _task(db, name)
        current = {k: row[k] for k in spec}
        current.update(inputs=json.loads(row["inputs"]), depends=json.loads(row["depends"]),
                       independent=bool(row["independent"]))
        if (len(plans) != 1 or plans[0]["data"] != _json(spec)
                or _json(current) != _json(spec) or row["revision"] != 1
                or row["owner"] not in (None, self.reviewer)):
            return "conflict"
        starts = [json.loads(r["data"]) for r in _events(db, event["task"], "review.started")
                  if json.loads(r["data"]).get("key") == key]
        decisions = [json.loads(r["data"]) for r in _events(db, event["task"], "review")
                     if json.loads(r["data"])["reason"] == name]
        if starts:
            start, = starts
            if (start["revision"] != event["revision"] or start["owner"] != self.reviewer
                    or start["epoch"] != row["epoch"] or start["task"] != name):
                return "conflict"
        if decisions:
            decision, = decisions
            if not starts or decision["revision"] != event["revision"]:
                return "conflict"
            if row["state"] == "cancelled":
                return "completed"  # source committed, interrupted assignment cleaned up
            if row["state"] == "accepted":
                return ("completed" if row["result"] == _json({"accept": decision["accept"]})
                        else "conflict")
        elif row["state"] == "accepted":
            return "conflict"
        if row["state"] == "cancelled":
            return "cancelled"
        return "started" if starts else "acknowledged"

    def lookup(self, key, event):
        try:
            with self._read() as (db, now, position):
                self._snapshot(db, event, now, position)
                return self._inspect(db, key, event)
        except (OSError, sqlite3.Error):
            return "unknown"
        except (KeyError, ValueError, TypeError):
            return "conflict"

    def started_at(self, key, event):
        """Return the authenticated entry time, including after interrupted work."""
        with self._read() as (db, now, position):
            self._snapshot(db, event, now, position)
            if self._inspect(db, key, event) in ("started", "completed", "cancelled"):
                for row in _events(db, event["task"], "review.started"):
                    if json.loads(row["data"]).get("key") == key:
                        return math.ceil(row["at"])
        return None

    def _allow(self, key, event, phase):
        self._bind(key, event)
        record = self.pulse.explain(key)
        _require(record["state"] == phase and record["event"] == event, "wrong request phase")
        _require(self.permitted() is True, "review not permitted")
        with self._read() as (db, now, position):
            view = self._snapshot(db, event, now, position)
            _require(_task(db, event["task"])["owner"] != self.reviewer, "producer cannot review")
            if phase != "sending":
                _require(self._inspect(db, key, event) == phase, "assignment mismatch")
            if phase == "started":
                _require(sum(json.loads(r["data"])["revision"] == event["revision"]
                             for r in _events(db, event["task"], "review.started")) == 1,
                         "multiple review entries")
                # Only our own verified entry can be excluded from a fresh policy check.
                _require(view["state"] == "started", "submission no longer waiting")
                view.pop("started")
                view["state"] = "waiting"
        _require(self.pulse.authorize(key, view), "authorization denied")

    def submit(self, key, event):
        with self.pulse.gate():
            self._allow(key, event, "sending")
            self.nexus.plan([self._plan(key, event)])
            return self.lookup(key, event)

    def dispatch(self, key):
        with self.pulse.gate():
            event = self.pulse.explain(key)["event"]
            self._bind(key, event)
            view = self.view(event) if self.permitted() is True else None
            return self.pulse.dispatch(key, view, self)

    def claim(self, key, ttl=60):
        with self.pulse.gate():
            event = self.pulse.explain(key)["event"]
            self._allow(key, event, "acknowledged")
            return self.nexus.claim(self._plan(key, event)["id"], self.reviewer, ttl)

    def _check(self, db, key, event, ticket):
        task = self.nexus.check(db, ticket)
        _require(task["id"] == self._plan(key, event)["id"] and task["owner"] == self.reviewer,
                 "wrong ticket")
        actor = db.execute("SELECT available FROM participants WHERE id=?", (self.reviewer,)).fetchone()
        _require(actor["available"], "reviewer unavailable")
        source = _task(db, event["task"])
        _require(source["state"] == "submitted" and source["revision"] == event["revision"]
                 and source["owner"] != task["owner"], "stale submission")
        candidate = json.loads(source["result"])
        _require(_digest(candidate) == event["payload"]["digest"], "changed candidate")
        return candidate

    def _decide(self, key, event, ticket, accept):
        # NEXUS 0.1.0 review opens its own tx. Decorate that transaction on
        # an isolated view so its commit fence also covers the reviewer lease.
        from genesis_nexus import Nexus

        @contextmanager
        def guarded_tx():
            with self.nexus.tx() as db:
                self._check(db, key, event, ticket)
                yield db

        guarded = copy(self.nexus)
        guarded.tx = guarded_tx
        Nexus.review(guarded, event["task"], event["revision"], accept, ticket["task"])

    def run(self, key, ticket, worker):
        """Synchronous local reviewer. A failed run needs explicit recovery."""
        _require(not self.pulse.gate_held(), "call run outside the host gate")
        _require(callable(worker), "missing reviewer")
        with self.pulse.gate():
            event = self.pulse.explain(key)["event"]
            self._allow(key, event, "acknowledged")
            with self.nexus.tx() as db:
                candidate = self._check(db, key, event, ticket)
                self.nexus.event(db, "review.started", event["task"],
                                 dict(ticket, key=key, revision=event["revision"]))
            _require(self.pulse.reconcile(key, self)["state"] == "started", "entry uncertain")
            self._allow(key, event, "started")
            # Reconciliation itself may have consumed the remaining lease.
            with self.nexus.tx() as db:
                self._check(db, key, event, ticket)
        accept = worker(candidate)
        _require(type(accept) is bool, "invalid verdict")
        with self.pulse.gate():
            self._allow(key, event, "started")
            self._decide(key, event, ticket, accept)
            self.nexus.finish(ticket, {"accept": accept})
            self.nexus.review(ticket["task"], ticket["revision"], True, "decision recorded")
            return self.pulse.reconcile(key, self)

    def recover(self, key):
        """Abandon stranded assignments after quiescence. Never replay a reviewer."""
        with self.pulse.gate():
            record = self.pulse.explain(key)
            event = record["event"]
            if record["state"] not in ("sending", "unknown", "acknowledged", "started", "conflict"):
                return record
            if self.lookup(key, event) in ("acknowledged", "started"):
                self.nexus.cancel(self._plan(key, event)["id"])
            return self.pulse.reconcile(key, self)
