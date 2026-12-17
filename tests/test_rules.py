"""Pure decisions for the Pulse 0.1.0 event contract."""

from copy import deepcopy
from datetime import datetime, timezone
from unittest import TestCase

from genesis_pulse.rules import decide, fingerprint, key, policy, validate_event
from genesis_pulse.rules import validate_policy, validate_view


DIGEST = "a" * 64
DAY = 86_400


def event(kind="submitted", **overrides):
    payloads = {
        "submitted": {"digest": DIGEST},
        "scheduled": {"due": 900},
        "price": {"old": 1500, "new": 1800, "currency": "USD", "sku": "sku-1"},
        "text": {"text": "A supplier changed the offer conditions."},
    }
    return {
        "project": "demo", "source": "reviews", "epoch": "epoch-1", "seq": 1,
        "event_id": "event-1", "task": "delivery-7", "revision": 2,
        "kind": kind, "at": 0, "payload": payloads[kind], **overrides,
    }


def view(now=900, **overrides):
    return {
        "epoch": "epoch-1", "through": now, "position": 1, "as_of": now,
        "state": "waiting", "revision": 2, "digest": DIGEST, **overrides,
    }


def utc(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


# The 24 independent slices in pulse-17/expectation. The host summarizes
# verified ordering and the resulting task state rather than passing raw logs.
SLICES = (
    ("short coverage", 900, view(through=899), "UNKNOWN", "insufficient_coverage"),
    ("missing sequence", 900, view(position=0), "UNKNOWN", "insufficient_position"),
    ("changed epoch", 900, view(epoch="epoch-2"), "UNKNOWN", "epoch_mismatch"),
    ("verified after retraction", 1201, view(1201), "REQUEST", "review_overdue"),
    ("one second early", 899, view(899), "WAIT", "not_due"),
    ("quiet deadline", 900, view(), "REQUEST", "review_overdue"),
    ("started at deadline", 900, view(state="started", started=900), "CLOSE", "review_started_timely"),
    ("late read", 1200, view(1200, through=900), "REQUEST", "review_overdue"),
    ("10:12 cut, actual 10:14 start", 900, view(through=720, as_of=720), "UNKNOWN", "stale_snapshot"),
    ("same cut, actual no start", 900, view(through=720, as_of=720), "UNKNOWN", "stale_snapshot"),
    ("gap hides a start", 900, view(gap=True, as_of=720), "UNKNOWN", "source_gap"),
    ("out of order then complete", 900, view(position=3, state="started", started=840), "CLOSE", "review_started_timely"),
    ("duplicate unrelated event", 900, view(position=2), "REQUEST", "review_overdue"),
    ("older revision started", 900, view(position=2), "REQUEST", "review_overdue"),
    ("source offline", 900, None, "UNKNOWN", "missing_view"),
    ("10:16 start in history", 1200, view(1200, state="started", started=960), "CLOSE", "review_started_late"),
    ("10:16 start only in snapshot", 1200, view(1200, state="started"), "CLOSE", "review_start_time_unknown"),
    ("late decision, unknown start", 1200, view(1200, state="decided"), "CLOSE", "review_start_time_unknown"),
    ("cancelled delivery", 900, view(state="cancelled"), "CLOSE", "cancelled"),
    ("newer delivery", 900, view(revision=3), "CLOSE", "revision_advanced"),
    ("stale snapshot hides cancellation", 900, view(as_of=899), "UNKNOWN", "stale_snapshot"),
    ("start retracted", 900, view(retracted=True), "UNKNOWN", "retracted_evidence"),
    ("new epoch hides earlier start", 900, view(epoch="epoch-2", as_of=899), "UNKNOWN", "epoch_mismatch"),
    ("clock rolled back behind snapshot", 900, view(as_of=960), "UNKNOWN", "future_evidence"),
)


class SliceTests(TestCase):
    def test_twenty_four_independent_slices(self):
        self.assertEqual(len(SLICES), 24)
        totals = {}
        for name, now, observed, expected, reason in SLICES:
            with self.subTest(name=name):
                result = decide(event(), observed, policy(), now)
                self.assertEqual((result["decision"], result["reason"]), (expected, reason))
                self.assertEqual(result["due"], 900)
                self.assertEqual(result["action"], "inspect_review_delay")
                totals[expected] = totals.get(expected, 0) + 1
        self.assertEqual(totals, {"WAIT": 1, "CLOSE": 7, "REQUEST": 5, "UNKNOWN": 11})

    def test_eleven_timelines_each_recovered_or_unavailable(self):
        held = {name: observed for name, _, observed, outcome, _ in SLICES if outcome == "UNKNOWN"}
        recovered_states = {
            "10:12 cut, actual 10:14 start": {"state": "started", "started": 840},
            "gap hides a start": {"state": "started", "started": 850, "position": 3},
            "stale snapshot hides cancellation": {"state": "cancelled"},
            "new epoch hides earlier start": {"state": "started", "started": 895},
        }
        self.assertEqual(len(held), 11)
        # The research timelines span 30 days without expiry. The product's
        # default one-day limit is exercised separately.
        rules = policy(max_age=30 * DAY)
        outcomes = []
        for recovers in (False, True):
            for name, first in held.items():
                with self.subTest(recovers=recovers, name=name):
                    state = recovered_states.get(name, {"state": "waiting"})
                    decisions = []
                    for delay in (0, 60, 300, 600, DAY, 30 * DAY):
                        now = 900 + delay
                        current = first if delay == 0 else None
                        if recovers and delay >= 300:
                            current = view(now, **state)
                        result = decide(event(), current, rules, now)
                        decisions.append(result["decision"])
                        if result["decision"] == "UNKNOWN":
                            self.assertGreater(result["next_at"], now)
                    after_recovery = "CLOSE" if name in recovered_states else "REQUEST"
                    expected = ["UNKNOWN"] * 6 if not recovers else ["UNKNOWN"] * 2 + [after_recovery] * 4
                    self.assertEqual(decisions, expected)
                    outcomes.append(decisions[2])
        self.assertEqual(outcomes.count("UNKNOWN"), 11)
        self.assertEqual(outcomes.count("REQUEST"), 7)
        self.assertEqual(outcomes.count("CLOSE"), 4)

    def test_missing_and_inconsistent_source_evidence(self):
        for observed, reason in (
            (None, "missing_view"),
            (view(through=901), "future_evidence"),
            (view(started=901, state="started"), "future_evidence"),
            (view(started=800), "inconsistent_state"),
            (view(revision=1), "revision_behind"),
            (view(state="current"), "inconsistent_state"),
            (view(digest="b" * 64), "digest_mismatch"),
            ({field: value for field, value in view().items() if field != "digest"}, "digest_mismatch"),
        ):
            with self.subTest(reason=reason, observed=observed):
                result = decide(event(), observed, policy(), 900)
                self.assertEqual((result["decision"], result["reason"], result["next_at"]), ("UNKNOWN", reason, 960))
        self.assertEqual(decide(event(at=5), view(905, started=4, state="started"), policy(), 905)["reason"], "invalid_start_time")

    def test_timely_and_late_review_metadata(self):
        timely = decide(event(), view(state="decided", started=900), policy(), 900)
        late = decide(event(), view(1200, state="started", started=960), policy(), 1200)
        self.assertEqual((timely["started"], timely["overdue"]), (900, 0))
        self.assertEqual((late["started"], late["overdue"]), (960, 60))

    def test_start_or_decision_for_another_digest_cannot_close_submission(self):
        for state in ("started", "decided"):
            with self.subTest(state=state):
                result = decide(event(), view(state=state, started=899, digest="b" * 64), policy(), 900)
                self.assertEqual((result["decision"], result["reason"]), ("UNKNOWN", "digest_mismatch"))

    def test_cancellation_for_another_digest_cannot_close_submission(self):
        result = decide(event(), view(state="cancelled", digest="b" * 64), policy(), 900)
        self.assertEqual((result["decision"], result["reason"]), ("UNKNOWN", "digest_mismatch"))

    def test_first_second_past_review_deadline(self):
        result = decide(event(), view(901), policy(), 901)
        self.assertEqual((result["decision"], result["due"], result["overdue"]), ("REQUEST", 900, 1))

    def test_expiry_bounds_unverified_source(self):
        end = 900 + DAY
        uncertain = decide(event(), None, policy(), end)
        self.assertEqual((uncertain["decision"], uncertain["next_at"]), ("UNKNOWN", end + 1))
        self.assertEqual(decide(event(), None, policy(), end + 1)["decision"], "EXPIRED")


class ValidationTests(TestCase):
    def test_event_schema(self):
        invalid = (
            event(seq=True), event(seq=0), event(revision=0), event(at=-1),
            event(at=0.0), event(epoch="a" * 129), event(task="has space"), event(project="çeşit"),
            event(extra=1), event(caused_by=""), event(caused_by="not/valid"),
            event(payload={"digest": "A" * 64}), event(payload={"digest": DIGEST, "extra": 1}),
            event("scheduled", at=901), event("scheduled", payload={"due": False}),
            event("price", payload={"old": 0, "new": 1, "currency": "USD", "sku": "x"}),
            event("price", payload={"old": 1, "new": True, "currency": "USD", "sku": "x"}),
            event("price", payload={"old": 1, "new": 1, "currency": "TRY", "sku": "x"}),
            event("text", payload={"text": []}), event("text", payload={"text": "\ud800"}),
            [], None, {"project": "demo"},
        )
        for item in invalid:
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    validate_event(item)
        self.assertIsNone(validate_event(event(project="A" * 128)))

    def test_view_and_policy_schema(self):
        self.assertIsNone(validate_view(None))
        for item in (
            {}, [], view(through=True), view(position=-1), view(as_of=-1), view(gpu=1),
            view(retracted=None), view(revision=False), view(state="invalid"), view(extra=False),
        ):
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    validate_view(item)
        for overrides in (
            {"version": 0}, {"delay": False}, {"budget": -1}, {"max_age": -1},
            {"window_start": 1440}, {"window_end": 1441}, {"window_end": 0},
            {"timezone": "../UTC"}, {"timezone": "Bad/Timezone"}, {"timezone": ""},
            {"allowed": 1}, {"requires_gpu": 0}, {"threshold_pct": -1}, {"extra": 1},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    policy(**overrides)
        self.assertIsNone(validate_policy(policy()))
        with self.assertRaises(ValueError):
            validate_policy({"version": 1})
        with self.assertRaises(ValueError):
            decide(event(), view(), policy(), True)

    def test_purity_and_hash_semantics(self):
        submitted, observed, rules = event(), view(), policy()
        original = deepcopy((submitted, observed, rules))
        self.assertEqual(
            decide(submitted, observed, rules, 900),
            decide(submitted, observed, rules, 900),
        )
        self.assertEqual((submitted, observed, rules), original)
        original_key, original_fingerprint = key(submitted), fingerprint(submitted)
        self.assertRegex(original_key, r"^[a-f0-9]{64}$")
        self.assertRegex(original_fingerprint, r"^[a-f0-9]{64}$")
        transported = event(epoch="epoch-2", seq=2, event_id="different")
        self.assertEqual(key(transported), original_key)
        self.assertEqual(fingerprint(transported), original_fingerprint)
        for altered in (event(at=1), event(payload={"digest": "b" * 64}), event(caused_by="request-1")):
            self.assertEqual(key(altered), original_key)
            self.assertNotEqual(fingerprint(altered), original_fingerprint)
        for altered in (event(project="other"), event(source="other"), event(task="other"), event(revision=1), event("text")):
            self.assertNotEqual(key(altered), original_key)
            self.assertNotEqual(fingerprint(altered), original_fingerprint)
        self.assertEqual(fingerprint(submitted), fingerprint(dict(reversed(list(submitted.items())))))


class SchedulingTests(TestCase):
    def test_single_scheduled_occurrence_without_a_view(self):
        scheduled = event("scheduled")
        for now, expected, next_at in (
            (899, "WAIT", 900), (900, "REQUEST", None), (901, "EXPIRED", None),
        ):
            with self.subTest(now=now):
                result = decide(scheduled, None, policy(max_age=0), now)
                self.assertEqual((result["decision"], result["next_at"], result["action"]), (expected, next_at, "check"))
        self.assertEqual(decide(event("scheduled", at=899), None, policy(), 898)["decision"], "UNKNOWN")

    def test_late_restart_only_evaluates_the_supplied_occurrence(self):
        scheduled = event("scheduled")
        self.assertEqual(decide(scheduled, None, policy(), 900 + 3 * DAY)["decision"], "EXPIRED")
        self.assertEqual(decide(scheduled, None, policy(max_age=3 * DAY), 900 + 3 * DAY)["decision"], "REQUEST")

    def test_policy_delay_uses_occurrence_and_budget_is_engine_owned(self):
        self.assertEqual(decide(event(at=20), None, policy(delay=10), 29)["next_at"], 30)
        self.assertEqual(decide(event(), view(), policy(budget=0), 900)["decision"], "REQUEST")
        self.assertEqual(decide(event(), view(), policy(allowed=False), 900)["reason"], "policy_disallowed")
        self.assertEqual(decide(event("scheduled"), None, policy(requires_gpu=True), 900)["reason"], "gpu_unavailable")
        self.assertEqual(decide(event(), view(gpu=True), policy(requires_gpu=True), 900)["decision"], "REQUEST")
        self.assertEqual(decide(event(), view(gpu=False), policy(requires_gpu=True), 900)["reason"], "gpu_unavailable")

    def test_self_generated_events_never_request(self):
        for kind in ("submitted", "scheduled", "price", "text"):
            with self.subTest(kind=kind):
                result = decide(event(kind, caused_by="request-1"), None, policy(), 0)
                self.assertEqual((result["decision"], result["reason"], result["next_at"]), ("SUPPRESS", "self_generated", None))

    def test_same_day_and_wrapping_window_boundaries(self):
        scheduled = event("scheduled")
        day_policy = policy(window_start=60, window_end=120)
        night_policy = policy(window_start=23 * 60, window_end=60)
        for active_policy, now, expected, next_at in (
            (day_policy, 59 * 60 + 59, "DEFER", 60 * 60),
            (day_policy, 60 * 60, "REQUEST", None),
            (day_policy, 120 * 60 - 1, "REQUEST", None),
            (day_policy, 120 * 60, "DEFER", DAY + 900 + 1),
            (night_policy, 60 * 60 - 1, "REQUEST", None),
            (night_policy, 60 * 60, "DEFER", 23 * 60 * 60),
            (night_policy, 23 * 60 * 60, "REQUEST", None),
            (night_policy, DAY, "REQUEST", None),
        ):
            with self.subTest(active_policy=active_policy, now=now):
                result = decide(scheduled, None, active_policy, now)
                self.assertEqual((result["decision"], result["next_at"]), (expected, next_at))

    def test_iana_time_zone_and_daylight_saving(self):
        policy_gap = policy(timezone="Europe/Berlin", window_start=150, window_end=210, max_age=3 * DAY)
        policy_missing = policy(timezone="Europe/Berlin", window_start=150, window_end=165, max_age=3 * DAY)
        policy_fold = policy(timezone="Europe/Berlin", window_start=90, window_end=165, max_age=3 * DAY)
        for active_policy, now, next_at in (
            (policy_gap, "2026-03-29T00:55:00", "2026-03-29T01:00:00"),
            (policy_missing, "2026-03-29T00:55:00", "2026-03-30T00:30:00"),
            (policy_fold, "2026-10-25T00:50:00", "2026-10-25T01:00:00"),
        ):
            with self.subTest(now=now, next_at=next_at):
                t, opening = utc(now), utc(next_at)
                scheduled = event("scheduled", at=t, payload={"due": t})
                result = decide(scheduled, None, active_policy, t)
                self.assertEqual((result["reason"], result["next_at"]), ("outside_window", opening))
                self.assertEqual(decide(scheduled, None, active_policy, opening)["decision"], "REQUEST")
        submitted_at = utc("2026-03-29T00:55:00")
        start = decide(event(at=submitted_at), None, policy_gap, submitted_at)
        self.assertEqual(start["due"], utc("2026-03-29T01:10:00"))

    def test_iana_transition_can_open_a_window_between_utc_minutes(self):
        now = utc("1972-01-07T00:43:48")
        opening = utc("1972-01-07T00:44:30")
        scheduled = event("scheduled", at=now, payload={"due": now})
        rules = policy(timezone="Africa/Monrovia", window_start=44, window_end=45)
        result = decide(scheduled, None, rules, now)
        self.assertEqual((result["reason"], result["next_at"]), ("outside_window", opening))
        self.assertEqual(decide(scheduled, None, rules, opening)["decision"], "REQUEST")
        expired_rules = {**rules, "max_age": opening - now - 1}
        self.assertEqual(decide(scheduled, None, expired_rules, opening)["decision"], "EXPIRED")

    def test_price_threshold_uses_exact_integer_arithmetic_and_stable_evidence(self):
        current = view(0, state="current", stable=True)
        for old, new, expected in (
            (1500, 1800, "REQUEST"), (1500, 1650, "REQUEST"),
            (1500, 1649, "CLOSE"), (1500, 1499, "CLOSE"),
            (10**15, 11 * 10**14 - 1, "CLOSE"),
        ):
            with self.subTest(old=old, new=new):
                price = event("price", payload={"old": old, "new": new, "currency": "USD", "sku": "A"})
                result = decide(price, current, policy(), 0)
                self.assertEqual((result["decision"], result["action"]), (expected, "reprice"))
        self.assertEqual(decide(event("price"), view(0, state="current"), policy(), 0)["reason"], "unstable_source")
        self.assertEqual(decide(event("price"), view(0, state="waiting", stable=True), policy(), 0)["decision"], "UNKNOWN")

    def test_text_requires_complete_current_view_and_policy(self):
        text = event("text")
        result = decide(text, view(0, state="current"), policy(), 0)
        self.assertEqual((result["decision"], result["reason"], result["action"]), ("DEFER", "needs_interpretation", "interpret"))
        self.assertEqual(decide(text, None, policy(), 0)["decision"], "UNKNOWN")
        self.assertEqual(decide(text, view(0, state="current"), policy(allowed=False), 0)["reason"], "policy_disallowed")
