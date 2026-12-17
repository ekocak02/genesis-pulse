import tempfile
import unittest
from pathlib import Path

from genesis_pulse.advice import consult


DECISION = {"decision": "DEFER", "reason": "needs_interpretation", "action": "interpret"}
CONTEXT = {
    "project": "procurement",
    "source": "suppliers",
    "epoch": "first",
    "event_id": "notice-17",
    "revision": 2,
    "policy_version": 3,
    "summary": "Supplier changes minimum quantity for catalog stock.",
    "question": "Which quotes might be affected?",
    "options": ["current_quotes", "future_quotes"],
}


def reply(request, **overrides):
    return {
        "schema_version": 1,
        "request_id": request.request_id,
        "option": "current_quotes",
        "evaluator_version": "fake-1",
        **overrides,
    }


class AdviceTests(unittest.TestCase):
    def setUp(self):
        self.decision = dict(DECISION)
        self.context = {**CONTEXT, "options": list(CONTEXT["options"])}
        self.calls = []

    def provider(self, request):
        self.calls.append(request)
        return reply(request)

    def test_request_and_suggestion_have_only_approved_data(self):
        self.decision["event"] = {"payload": {"text": "unapproved raw text"}}

        def provider(request):
            self.calls.append(request)
            self.assertEqual(request.schema_version, 1)
            self.assertEqual(request.event_id, self.context["event_id"])
            self.assertEqual(request.revision, self.context["revision"])
            self.assertEqual(request.policy_version, self.context["policy_version"])
            self.assertEqual(request.summary, self.context["summary"])
            self.assertEqual(request.question, self.context["question"])
            self.assertEqual(request.options, tuple(self.context["options"]))
            self.assertNotIn("unapproved raw text", repr(request))
            with self.assertRaises(AttributeError):
                request.summary = "changed"
            with self.assertRaises(TypeError):
                request.options[0] = "changed"
            return reply(request, score=0.75)

        result = consult(self.decision, self.context, provider)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result, {"status": "suggested", **reply(self.calls[0], score=0.75)})
        self.assertEqual(self.context, CONTEXT)
        self.assertEqual(self.decision, {
            **DECISION, "event": {"payload": {"text": "unapproved raw text"}},
        })

    def test_abstention_and_default_preserve_deferral(self):
        result = consult(self.decision, self.context, lambda request: reply(request, option=None))
        self.assertEqual(result["status"], "abstained")
        self.assertIsNone(result["option"])
        self.assertEqual(consult(self.decision, self.context), {
            "status": "fallback", "reason": "no_provider",
        })
        self.assertEqual(self.decision, DECISION)

    def test_only_interpretation_deferrals_call_provider(self):
        decisions = [
            None,
            {**DECISION, "decision": "REQUEST"},
            {**DECISION, "decision": "UNKNOWN"},
            {**DECISION, "decision": "WAIT"},
            {**DECISION, "reason": "outside_window"},
            {**DECISION, "action": "reprice"},
        ]
        for decision in decisions:
            with self.subTest(decision=decision):
                self.assertEqual(consult(decision, self.context, self.provider), {
                    "status": "not_applicable", "reason": "not_eligible",
                })
        self.assertEqual(self.calls, [])

    def test_malformed_context_never_calls_provider(self):
        changes = [
            {"authority": "write"}, {"revision": True}, {"policy_version": 0},
            {"options": []}, {"options": ["duplicate", "duplicate"]},
            {"options": ["run shell"]}, {"summary": " "}, {"event_id": "bad/path"},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.assertEqual(consult(self.decision, {**self.context, **change}, self.provider), {
                    "status": "fallback", "reason": "invalid_context",
                })
        self.assertEqual(self.calls, [])

    def test_provider_failure_and_timeout_preserve_deferral(self):
        for error, reason in [(RuntimeError("private"), "provider_error"),
                              (TimeoutError("private"), "provider_timeout")]:
            def provider(request):
                self.calls.append(request)
                raise error

            with self.subTest(reason=reason):
                self.assertEqual(consult(self.decision, self.context, provider), {
                    "status": "fallback", "reason": reason,
                })
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.decision, DECISION)

    def test_untrusted_reply_validation(self):
        changes = [
            {"authority": "dispatch"}, {"option": "unlisted"}, {"option": ["unlisted"]},
            {"schema_version": True}, {"schema_version": 2}, {"evaluator_version": ""},
            {"score": True}, {"score": 1.1}, {"score": float("nan")}, {"score": float("inf")},
        ]
        for change in changes:
            with self.subTest(change=change):
                result = consult(self.decision, self.context, lambda request: reply(request, **change))
                self.assertEqual(result, {"status": "fallback", "reason": "invalid_reply"})
        self.assertEqual(consult(self.decision, self.context, lambda request: {}), {
            "status": "fallback", "reason": "invalid_reply",
        })

    def test_previous_request_cannot_supply_current_advice(self):
        old_result = consult(self.decision, self.context, self.provider)
        old_reply = reply(self.calls[0])
        self.assertEqual(old_result["status"], "suggested")
        for change in [{"revision": 3}, {"policy_version": 4}, {"epoch": "new"},
                       {"event_id": "other-notice"}, {"summary": "New approved summary"},
                       {"question": "Another question?"}, {"options": ["current_quotes"]}]:
            with self.subTest(change=change):
                result = consult(self.decision, {**self.context, **change}, lambda request: old_reply)
                self.assertEqual(result, {"status": "fallback", "reason": "invalid_reply"})

    def test_rules_only_open_advice_for_text_with_verified_coverage(self):
        from genesis_pulse.rules import decide, policy

        event, current = self.interpretation_case()
        rule_policy = policy(version=self.context["policy_version"])
        price = {**event, "kind": "price", "payload": {
            "old": 1500, "new": 1800, "currency": "USD", "sku": "stock-7",
        }}
        needs_advice = decide(event, current, rule_policy, now=100)
        unknown = decide(event, {**current, "gap": True}, rule_policy, now=100)
        deterministic = decide(price, current, rule_policy, now=100)
        self.assertEqual(unknown["decision"], "UNKNOWN")
        self.assertEqual(deterministic["decision"], "REQUEST")
        self.assertEqual(consult(unknown, self.context, self.provider)["status"], "not_applicable")
        self.assertEqual(consult(deterministic, self.context, self.provider)["status"], "not_applicable")
        self.assertEqual(self.calls, [])
        self.assertEqual(consult(needs_advice, self.context, self.provider)["status"], "suggested")
        self.assertEqual(len(self.calls), 1)

    def test_engine_deferral_survives_suggestion_and_reopening_without_provider(self):
        from genesis_pulse import Pulse, policy

        event, current = self.interpretation_case()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pulse.db"
            pulse = Pulse(path, event["project"], clock=lambda: 100)
            pulse.configure(policy(version=self.context["policy_version"]))
            key = pulse.ingest(event)
            decisions = pulse.tick({key: current})
            self.assertEqual(len(decisions), 1)
            decision = decisions[0]
            self.assertEqual(decision["key"], key)
            self.assertEqual(decision["decision"], "DEFER")
            self.assertEqual(decision["reason"], "needs_interpretation")
            before = pulse.explain(key)
            self.assertEqual(consult(decision, self.context, self.provider)["status"], "suggested")
            self.assertEqual(pulse.pending(), [])

            reopened = Pulse(path, event["project"], clock=lambda: 100)
            after = reopened.explain(key)
            self.assertEqual(after, before)
            self.assertEqual(consult(after, self.context)["reason"], "no_provider")
            self.assertEqual(reopened.pending(), [])

    def interpretation_case(self):
        event = {field: self.context[field] for field in (
            "project", "source", "epoch", "event_id", "revision",
        )}
        event.update({
            "seq": 1, "task": "stock-7", "kind": "text", "at": 100,
            "payload": {"text": "Synthetic update for quote review."},
        })
        current = {
            "epoch": event["epoch"], "revision": event["revision"], "position": event["seq"],
            "through": 100, "as_of": 100, "state": "current", "stable": True,
        }
        return event, current
