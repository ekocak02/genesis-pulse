"""Single-host durable decisions. See docs/engine.md for the trust boundary."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

from . import rules


_SCHEMA = (
    "CREATE TABLE ledger (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)",
    """CREATE TABLE receipts (
        source TEXT, epoch TEXT, event_id TEXT, seq INTEGER, digest TEXT,
        PRIMARY KEY(source,epoch,event_id), UNIQUE(source,epoch,seq))""",
    """CREATE TABLE intents (
        key TEXT PRIMARY KEY, source TEXT, task TEXT, kind TEXT, revision INTEGER,
        state TEXT, next_at INTEGER, dirty INTEGER, since INTEGER, data TEXT)""",
    "CREATE INDEX revisions ON intents(source,task,kind,revision)",
    "CREATE INDEX wake ON intents(next_at)",
    "CREATE INDEX changed ON intents(dirty) WHERE dirty=1",
    "CREATE INDEX states ON intents(state)",
    "CREATE TABLE transitions (key TEXT, data TEXT)",
    "CREATE INDEX trail ON transitions(key)",
)
_STATES = dict(REQUEST="requested", WAIT="waiting", DEFER="deferred", UNKNOWN="unverified",
               CLOSE="closed", EXPIRED="expired", SUPPRESS="suppressed")
_OPEN = {"new", "requested", "waiting", "deferred", "unverified"}
_TARGET = {"acknowledged", "started", "completed", "cancelled", "unknown", "conflict"}
_UNSETTLED = {"sending", "unknown", "acknowledged", "started", "conflict"}


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _get(db, key):
    if type(key) is not str:
        raise ValueError("invalid intent key")
    row = db.execute("SELECT data FROM intents WHERE key=?", (key,)).fetchone()
    if row is None:
        raise ValueError("unknown intent")
    return json.loads(row[0])


def _record(db, item, meta, now, *, dirty=False):
    """Store current state plus a compact transition, in the caller's transaction."""
    event = item["event"]
    item.update(at=now, policy=meta["policy"], control=meta["control"],
                budget_used=meta["budget_used"])
    db.execute("""INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(key) DO UPDATE SET state=excluded.state, next_at=excluded.next_at,
        dirty=excluded.dirty, since=excluded.since, data=excluded.data""",
        (item["key"], event["source"], event["task"], event["kind"], event["revision"],
         item["state"], item["next_at"], dirty, item["since"], _encode(item)))
    step = {k: v for k, v in item.items() if k != "event"}
    step.update(epoch=event["epoch"], seq=event["seq"], event_id=event["event_id"])
    db.execute("INSERT INTO transitions VALUES (?,?)", (item["key"], _encode(step)))


def _obsolete(db, item, meta, now):
    # A submitted target remains tracked independently of its source's currency.
    item["superseded"] = True
    if item["state"] in _OPEN:
        item.update(state="closed", decision="CLOSE", reason="superseded",
                    since=None, next_at=None)
    _record(db, item, meta, now)


def _invalidate(db, item, meta, now, reason):
    item.pop("overdue", None)
    state = "new" if item["since"] is None else "unverified"
    item.update(state=state, decision="WAIT", reason=reason, next_at=now, view=None)
    _record(db, item, meta, now, dirty=True)


class Pulse:
    """SQLite ledger for one trusted project, one mode and a cooperating local host."""

    def __init__(self, path, project, *, mode="active", clock=time.time, readonly=False):
        if type(project) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", project):
            raise ValueError("invalid project")
        if mode not in ("active", "shadow") or not callable(clock):
            raise ValueError("invalid mode or clock")
        self.path = Path(path).resolve()
        self.project, self.mode, self.clock = project, mode, clock
        self._readonly = readonly
        self._context = threading.local()
        self._high_water = 0
        if self.path.exists() and self.path.stat().st_nlink != 1:
            raise ValueError("hard-linked ledger")
        if not readonly and (not self.path.exists() or not self.path.stat().st_size):
            with self.gate(), closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    for stmt in _SCHEMA:
                        db.execute(stmt)
                    meta = dict(schema=1, project=project, mode=mode, control="active",
                                policy=rules.policy(), configured=False, budget_used=0,
                                high_water=0, coverage=None, observed=None, missed_checks=0)
                    db.execute("INSERT INTO ledger VALUES (1,?)", (_encode(meta),))
        with self._transaction():
            pass

    def gate_held(self):
        """Is this instance's host gate held by the calling thread?"""
        return getattr(self._context, "owner", None) == os.getpid()

    @contextmanager
    def gate(self):
        """Serialize all cooperating writers. Nest on the same thread and instance."""
        if self._readonly:
            raise ValueError("read-only Pulse")
        if self.gate_held():
            yield
            return
        with open(str(self.path) + ".lock", "ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._context.owner = os.getpid()
            try:
                yield
            finally:
                self._context.owner = None
                fcntl.flock(lock, fcntl.LOCK_UN)

    @contextmanager
    def _transaction(self, write=False):
        # Deferred BEGIN, no DDL on reopen, no journal on unchanged polls.
        if write and self._readonly:
            raise ValueError("read-only Pulse")
        uri = self.path.as_uri() + ("?mode=ro" if self._readonly else "?mode=rw")
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.execute("BEGIN")
            row = db.execute("SELECT data FROM ledger WHERE id=1").fetchone()
            if not row:
                raise ValueError("invalid ledger")
            meta = json.loads(row[0])
            if (meta["schema"], meta["project"], meta["mode"]) != (1, self.project, self.mode):
                raise ValueError("ledger schema, project or mode mismatch")
            yield db, meta
            if write and (db.total_changes or _encode(meta) != row[0]):
                meta["high_water"] = max(meta["high_water"], self._high_water)
                db.execute("UPDATE ledger SET data=? WHERE id=1", (_encode(meta),))

    def _now(self, *, observe=True):
        value = self.clock()
        if type(value) not in (int, float) or not 0 <= value < 253402300800:
            raise ValueError("invalid clock")
        now = int(value)
        if observe:
            self._high_water = max(self._high_water, now)
        return now

    def ingest(self, event):
        return self.ingest_many([event])[0]

    def ingest_many(self, events):
        try:
            events = iter(events)
        except TypeError:
            raise ValueError("expected an iterable of events") from None
        keys = []
        with self.gate(), self._transaction(True) as (db, meta):
            now = self._now()
            for event in events:
                rules.validate_event(event)
                if event["project"] != self.project:
                    raise ValueError("event project mismatch")
                key = rules.key(event)
                keys.append(key)
                receipt = (event["source"], event["epoch"], event["event_id"], event["seq"],
                           hashlib.sha256(_encode(event).encode()).hexdigest())
                try:
                    db.execute("INSERT INTO receipts VALUES (?,?,?,?,?)", receipt)
                except sqlite3.IntegrityError:
                    if db.execute("""SELECT digest FROM receipts WHERE source=? AND epoch=?
                            AND event_id=? AND seq=?""", receipt[:4]).fetchone() == receipt[4:]:
                        continue
                    raise ValueError("event identity collision") from None

                fingerprint = rules.fingerprint(event)
                if db.execute("SELECT 1 FROM intents WHERE key=?", (key,)).fetchone():
                    item = _get(db, key)
                    if item["fingerprint"] != fingerprint:
                        raise ValueError("intent content collision")
                    if item["state"] in _OPEN and event["epoch"] != item["event"]["epoch"]:
                        item["event"] = event
                        _invalidate(db, item, meta, now, "epoch_changed")
                    continue

                if event["kind"] == "scheduled" and db.execute(
                    "SELECT 1 FROM intents WHERE source=? AND task=? AND kind='scheduled'",
                    (event["source"], event["task"]),
                ).fetchone():
                    raise ValueError("scheduled occurrence revision cannot change")
                result = rules.decide(event, None, meta["policy"], now)
                item = dict(key=key, event=event, fingerprint=fingerprint, state="new",
                            decision="WAIT", reason="ingested", next_at=result["due"],
                            due=result["due"], action=result["action"], ticket=None, view=None,
                            since=None, retries=0, superseded=False)
                if "caused_by" in event:
                    item.update(state="suppressed", decision="SUPPRESS",
                                reason=result["reason"], next_at=None)
                else:
                    last = db.execute("""SELECT data FROM intents
                        WHERE source=? AND task=? AND kind=? AND state!='suppressed'
                        ORDER BY revision DESC LIMIT 1""",
                        (event["source"], event["task"], event["kind"])).fetchone()
                    if last:
                        prior = json.loads(last[0])
                        if prior["event"]["revision"] > event["revision"]:
                            _obsolete(db, item, meta, now)
                            continue
                        _obsolete(db, prior, meta, now)
                _record(db, item, meta, now, dirty=True)
        return keys

    def configure(self, policy_dict):
        rules.validate_policy(policy_dict)
        with self.gate(), self._transaction(True) as (db, meta):
            current = meta["policy"]
            if policy_dict["version"] < current["version"] or (
                policy_dict["version"] == current["version"] and
                (meta["configured"] or db.execute("SELECT 1 FROM intents LIMIT 1").fetchone())
            ):
                raise ValueError("policy version must increase")
            meta.update(policy=policy_dict, configured=True)
            self._refresh(db, meta, "policy_changed")

    def control(self, operation):
        controls = dict(pause="paused", resume="active", disable="disabled", stop="stopped")
        if type(operation) is not str or operation not in controls:
            raise ValueError("invalid control")
        with self.gate(), self._transaction(True) as (db, meta):
            desired = controls[operation]
            if meta["control"] == desired:
                return
            if meta["control"] == "stopped" or (
                meta["control"] == "disabled" and desired != "stopped"
            ):
                raise ValueError("control is terminal")
            meta["control"] = desired
            self._refresh(db, meta, "control_changed")

    def _refresh(self, db, meta, reason):
        now = self._now()
        rows = db.execute("SELECT data FROM intents WHERE state IN (?,?,?,?,?)",
                          tuple(_OPEN)).fetchall()
        for row, in rows:
            _invalidate(db, json.loads(row), meta, now, reason)

    def _rollback(self, meta, now):
        return now < max(meta["high_water"], self._high_water)

    def _evaluate(self, item, view, meta, now):
        policy = meta["policy"]
        result = rules.decide(item["event"], view, policy, now)
        result["key"] = item["key"]
        expiry = result["due"] + policy["max_age"] + 1
        if item["superseded"]:
            result.update(decision="CLOSE", reason="superseded", next_at=None)
        elif self._rollback(meta, now):
            result.update(decision="DEFER", reason="clock_rollback",
                          next_at=max(self._high_water, meta["high_water"]))
        elif result["reason"] == "needs_interpretation" and meta["control"] != "active":
            result.update(reason=meta["control"], next_at=expiry)
        elif result["decision"] == "REQUEST":
            slot = item["ticket"] or meta["budget_used"] + 1
            if meta["control"] != "active":
                result.update(decision="DEFER", reason=meta["control"], next_at=expiry)
            elif slot > policy["budget"]:
                result.update(decision="DEFER", reason="budget_exhausted", next_at=expiry)
            else:
                result["next_at"] = expiry
        elif result["decision"] == "UNKNOWN":
            delay = (60, 300, 900)[min(item["retries"], 2)]
            result["next_at"] = min(now + delay, expiry)
            if result["reason"] == "future_event":
                result["next_at"] = min(result["next_at"], item["event"]["at"])
        elif result["decision"] == "DEFER" and (
            result["next_at"] is None or result["reason"] == "policy_disallowed"
        ):
            result["next_at"] = expiry
        return result

    @staticmethod
    def _apply(item, result, view, meta, now):
        label = result["decision"]
        item.pop("overdue", None)
        if (item["event"]["kind"] == "scheduled" and "checked_at" not in item
                and now >= result["due"] and result["reason"] != "clock_rollback"):
            item["checked_at"] = now
            meta["missed_checks"] += int(now > result["due"])
        if label == "REQUEST" and item["ticket"] is None:
            meta["budget_used"] += 1
            item["ticket"] = meta["budget_used"]
        if label == "UNKNOWN":
            if item["since"] is None:
                item["since"] = now
            item["retries"] += 1
        else:
            item.update(since=None, retries=0)
        if view is not None:
            meta["observed"] = dict(source=item["event"]["source"], key=item["key"],
                                    view=view, reason=result["reason"])
            # Only decisions that passed source verification can advance coverage.
            if (item["event"]["kind"] != "scheduled" and label in {"REQUEST", "CLOSE", "DEFER"}
                    and result["reason"] != "clock_rollback"):
                meta["coverage"] = meta["observed"]
        item.update(result)
        item.update(state=_STATES[label], view=view)

    def _run(self, views, write):
        if views is None:
            views = {}
        if type(views) is not dict:
            raise ValueError("expected view mapping")
        for key, view in views.items():
            if type(key) is not str or not re.fullmatch("[a-f0-9]{64}", key):
                raise ValueError("invalid view key")
            rules.validate_view(view)
        results = []
        with self._transaction(write) as (db, meta):
            now = self._now(observe=write)
            # Avoid scanning sleeping expectations. A supplied snapshot is an
            # explicit source wakeup, even if its next retry is still far away.
            query = ("SELECT data,dirty FROM intents WHERE rowid IN ("
                     "SELECT rowid FROM intents WHERE dirty=1 UNION "
                     "SELECT rowid FROM intents WHERE next_at<=?")
            args = [now]
            if views:
                query += " UNION SELECT rowid FROM intents WHERE key IN (SELECT value FROM json_each(?))"
                args.append(_encode(list(views)))
            rows = db.execute(query + ") ORDER BY rowid", args).fetchall()
            for row, dirty in rows:
                item = json.loads(row)
                if dirty and item["state"] == "suppressed":
                    results.append(dict(rules.decide(item["event"], None, meta["policy"], now),
                                        key=item["key"]))
                    if write:
                        db.execute("UPDATE intents SET dirty=0 WHERE key=?", (item["key"],))
                    continue
                if item["state"] not in _OPEN:
                    continue
                view = views.get(item["key"])
                result = self._evaluate(item, view, meta, now)
                if (item["decision"] == result["decision"] and
                        item["reason"] == result["reason"] and
                        item["next_at"] is not None and item["next_at"] > now):
                    if write and view and view != item["view"]:
                        retries = item["retries"]
                        result["next_at"] = item["next_at"]
                        self._apply(item, result, view, meta, now)
                        item["retries"] = retries
                        _record(db, item, meta, now)
                    continue
                self._apply(item, result, view, meta, now)
                if write:
                    _record(db, item, meta, now)
                results.append(result)
        return results

    def tick(self, views=None):
        with self.gate():
            return self._run(views, True)

    def simulate(self, views=None):
        return self._run(views, False)

    def explain(self, key):
        with self._transaction() as (db, meta):
            item = _get(db, key)
            item["history"] = [json.loads(row) for row, in db.execute(
                "SELECT data FROM transitions WHERE key=? ORDER BY rowid", (key,))]
            item.update(current_policy=meta["policy"], current_control=meta["control"])
            return item

    def _pending(self, db, meta, now):
        if self.mode != "active" or meta["control"] != "active" or self._rollback(meta, now):
            return []
        return [key for key, in db.execute("""SELECT key FROM intents
            WHERE state='requested' AND next_at>? ORDER BY rowid""", (now,))]

    def pending(self):
        with self._transaction() as (db, meta):
            return self._pending(db, meta, self._now(observe=False))

    def status(self):
        with self._transaction() as (db, meta):
            now = self._now(observe=False)
            counts = dict(db.execute("SELECT state,count(*) FROM intents GROUP BY state"))
            oldest, wake = db.execute("SELECT min(since),min(next_at) FROM intents").fetchone()
            if self.mode == "shadow":
                meta.update(simulated_budget_used=meta["budget_used"], budget_used=0)
            blockers = dict(db.execute("""SELECT json_extract(data,'$.reason'),count(*)
                FROM intents WHERE state IN ('unverified','deferred','sending','unknown','conflict')
                GROUP BY 1"""))
            return dict(meta, blockers=blockers, budget=meta["policy"]["budget"], next_at=wake,
                        pending=len(self._pending(db, meta, now)), oldest_unknown=oldest,
                        open=sum(counts.get(s, 0) for s in _OPEN | _UNSETTLED),
                        unknown=sum(counts.get(s, 0) for s in ("unverified", "sending", "unknown")),
                        clock_rollback=self._rollback(meta, now), states=counts)

    def authorize(self, key, view):
        """The host must retain gate() across reading evidence, checking and acting."""
        with self.gate(), self._transaction() as (db, meta):
            item = _get(db, key)
            phase = item["state"]
            sending = phase == "sending" and getattr(self._context, "sending", None) == key
            if self.mode != "active" or not (sending or phase in ("acknowledged", "started")):
                return False
            return self._evaluate(item, view, meta, self._now())["decision"] == "REQUEST"

    def dispatch(self, key, view, target):
        with self.gate():
            with self._transaction(True) as (db, meta):
                item = _get(db, key)
                if self.mode != "active" or item["state"] != "requested":
                    return item
                now = self._now()
                result = self._evaluate(item, view, meta, now)
                self._apply(item, result, view, meta, now)
                if result["decision"] == "REQUEST":
                    item.update(state="sending", reason="awaiting_target", next_at=None, since=now)
                _record(db, item, meta, now)
            if item["state"] != "sending":
                return item
            # Deliberately commit before calling out. A crash anywhere below
            # leaves 'sending' or a recorded target result, never 'requested'.
            self._context.sending = key
            try:
                return self._contact(item, target, submit=True)
            finally:
                self._context.sending = None

    def reconcile(self, key, target):
        with self.gate():
            with self._transaction() as (db, meta):
                item = _get(db, key)
            if self.mode != "active" or item["state"] not in _UNSETTLED:
                return item
            return self._contact(item, target, submit=False)

    def _contact(self, item, target, *, submit):
        try:
            method = target.submit if submit else target.lookup
            state = method(item["key"], item["event"])
            if type(state) is not str or state not in _TARGET:
                state = "unknown"
        except Exception:
            state = "unknown"
        started_at = None
        if not submit and state in {"started", "completed", "cancelled"}:
            # Optional metadata is independent of the target's lookup verdict.
            try:
                read = getattr(target, "started_at", None)
                observed = read(item["key"], item["event"]) if callable(read) else None
                if type(observed) is int and item["event"]["at"] <= observed < 253402300800:
                    started_at = observed
            except Exception:
                pass
        with self._transaction(True) as (db, meta):
            current = _get(db, item["key"])
            if current["state"] not in _UNSETTLED:
                return current
            if started_at is not None and current.get("started_at", started_at) != started_at:
                state = "conflict"
                started_at = None
            if current["state"] == state and (started_at is None or "started_at" in current):
                return current
            if started_at is not None:
                current.update(started=True, started_at=started_at,
                               overdue=max(0, started_at - current["due"]))
            now = self._now()
            if current.get("started") and state == "acknowledged":
                state = "conflict"
            if state == "started":
                current["started"] = True
            current.update(state=state, reason="target_" + state,
                           since=(current["since"] if current["since"] is not None
                                  else now) if state == "unknown" else None)
            _record(db, current, meta, now)
            return current
