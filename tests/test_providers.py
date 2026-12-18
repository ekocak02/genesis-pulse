import unittest
from unittest.mock import Mock

from genesis_pulse.advice import consult
from genesis_pulse.providers import JevProvider, SystemOneProvider


DECISION = dict(decision="DEFER", reason="needs_interpretation", action="interpret")
CRITERIA = dict(REVIEW="needs attention", IGNORE="no impact", ABSTAIN="uncertain")
CONTEXT = dict(project="p", source="s", epoch="e", event_id="x", revision=1,
               policy_version=1, summary="Synthetic data", question="Any impact?",
               options=list(CRITERIA))


def providers(answer, values, threshold=None, **observer):
    probs = dict(zip(CRITERIA, values))
    post = Mock(return_value={"answers": {"impact": {"choice": answer, "probabilities": probs}}})
    decide = Mock(return_value={"answer": answer, "probabilities": probs, "input_tokens": 32})
    config = dict(evaluator_version="v1", review_threshold=threshold, **observer)
    return (SystemOneProvider(post, criteria=CRITERIA, **config), post), (JevProvider(decide, **config), decide)


class ProviderTests(unittest.TestCase):
    def test_host_contract(self):
        (system, post), (jev, decide) = providers("REVIEW", (.7, .2, .1), .7)
        result = consult(DECISION, CONTEXT, system)
        self.assertEqual(result, consult(DECISION, CONTEXT, jev))
        self.assertEqual(result, dict(status="suggested", option="REVIEW", score=.7,
                                      evaluator_version="v1", schema_version=1,
                                      request_id=result["request_id"]))
        post.assert_called_once_with({
            "state": {"notice": CONTEXT["summary"]},
            "questions": {"impact": {"type": "choice", "instructions": CONTEXT["question"],
                                     "criteria": CRITERIA}},
        })
        decide.assert_called_once_with(CONTEXT["summary"], CONTEXT["question"],
                                       options=list(CRITERIA), qtype="choice")

    def test_only_review_has_a_cutoff(self):
        for answer, values, threshold, expected in [
            ("REVIEW", (.69, .2, .11), .7, None),
            ("REVIEW", (.69, .2, .11), None, "REVIEW"),
            ("IGNORE", (.2, .6, .2), .7, "IGNORE"),
            ("ABSTAIN", (0, 0, 1), None, None),
            ("REVIEW", (.5, .5, 0), None, None),
            ("IGNORE", (.5, .5, 0), None, None),
        ]:
            for provider, _ in providers(answer, values, threshold):
                result = consult(DECISION, CONTEXT, provider)
                self.assertEqual(result["option"], expected)
                self.assertEqual(result["status"], "suggested" if expected else "abstained")
                self.assertEqual(result["score"], max(values))

    def test_bad_predictions_fail_closed(self):
        for answer, values in [
            ("OTHER", (1, 0, 0)), ("IGNORE", (1, 0, 0)), ("ABSTAIN", (.5, .5, 0)),
            ("REVIEW", (1, 0)), ("REVIEW", (.7, .1, 0)), ("REVIEW", (True, 0, 0)),
            ("REVIEW", (1, -.1, .1)), ("REVIEW", (float("inf"), 0, 0)),
            ("REVIEW", (1, float("nan"), 0)), ("REVIEW", ("1", 0, 0)),
        ]:
            for provider, _ in providers(answer, values):
                with self.subTest(answer=answer, values=values, provider=type(provider)):
                    self.assertEqual(consult(DECISION, CONTEXT, provider)["status"], "fallback")

    def test_raw_prediction_supports_recalibration(self):
        for threshold in (.70, .65):
            outcomes = {}
            for answer, values in (("REVIEW", (.69, .2, .11)),
                                   ("ABSTAIN", (.2, .11, .69)),
                                   ("IGNORE", (.2, .69, .11))):
                retained = []
                for provider, _ in providers(answer, values, threshold, on_prediction=retained.append):
                    result = consult(DECISION, CONTEXT, provider)
                    expected = answer if answer == "IGNORE" or (answer == "REVIEW" and threshold == .65) else None
                    self.assertEqual(result["option"], expected)
                    self.assertEqual(result["score"], .69)
                    self.assertEqual(retained[-1], {
                        "schema_version": 1, "request_id": result["request_id"],
                        "evaluator_version": "v1", "choice": answer,
                        "probabilities": dict(zip(CRITERIA, values)),
                        "review_threshold": threshold,
                    })
                self.assertEqual(retained[0], retained[1])
                outcomes[answer] = result
            if threshold == .70:
                self.assertEqual(outcomes["REVIEW"], outcomes["ABSTAIN"])
            else:
                self.assertNotEqual(outcomes["REVIEW"], outcomes["ABSTAIN"])

    def test_observer_only_sees_valid_predictions_and_cannot_mutate_advice(self):
        retained = []
        for provider, transport in providers("IGNORE", (1, 0, 0), on_prediction=retained.append):
            self.assertEqual(consult({}, CONTEXT, provider)["status"], "not_applicable")
            transport.assert_not_called()
            self.assertEqual(consult(DECISION, CONTEXT, provider)["status"], "fallback")
        self.assertEqual(retained, [])

        def mutate(prediction):
            prediction["choice"] = "IGNORE"
            prediction["probabilities"]["REVIEW"] = 0

        for provider, _ in providers("REVIEW", (1, 0, 0), on_prediction=mutate):
            result = consult(DECISION, CONTEXT, provider)
            self.assertEqual((result["option"], result["score"]), ("REVIEW", 1))

        failed = Mock(side_effect=RuntimeError)
        for provider, _ in providers("REVIEW", (1, 0, 0), on_prediction=failed):
            self.assertEqual(consult(DECISION, CONTEXT, provider),
                             {"status": "fallback", "reason": "provider_error"})

    def test_no_call_for_ineligible_or_mismatched_criteria(self):
        for provider, transport in providers("REVIEW", (1, 0, 0)):
            self.assertEqual(consult({}, CONTEXT, provider)["status"], "not_applicable")
            transport.assert_not_called()
            if isinstance(provider, SystemOneProvider):
                context = dict(CONTEXT, options=["REVIEW", "IGNORE"])
                self.assertEqual(consult(DECISION, context, provider)["status"], "fallback")
                transport.assert_not_called()
            transport.side_effect = TimeoutError
            self.assertEqual(consult(DECISION, CONTEXT, provider)["reason"], "provider_timeout")

    def test_host_defined_options_and_malformed_envelopes(self):
        context = dict(CONTEXT, options=["later", "now"])
        probs = {"now": .6, "later": .4}
        post = Mock(return_value={"answers": {"impact": {"choice": "now", "probabilities": probs}}})
        decide = Mock(return_value={"answer": "now", "probabilities": probs})
        system = SystemOneProvider(post, criteria={"now": "urgent", "later": "can wait"},
                                   evaluator_version="v1", review_threshold=.9)
        jev = JevProvider(decide, evaluator_version="v1", review_threshold=.9)
        for provider, transport in [(system, post), (jev, decide)]:
            self.assertEqual(consult(DECISION, context, provider)["option"], "now")
            probs["other"] = 0
            self.assertEqual(consult(DECISION, context, provider)["status"], "fallback")
            del probs["other"]
            for malformed in [None, {}, {"answers": {"impact": []}}]:
                transport.return_value = malformed
                self.assertEqual(consult(DECISION, context, provider)["status"], "fallback")

    def test_invalid_configuration(self):
        for value in [False, -.1, 1.1, float("nan"), "0.7"]:
            with self.assertRaises(ValueError):
                JevProvider(Mock(), evaluator_version="v1", review_threshold=value)
        with self.assertRaises(ValueError):
            SystemOneProvider(Mock(), evaluator_version="v1", criteria={"YES": " "})
        with self.assertRaises(TypeError):
            JevProvider(Mock(), evaluator_version="v1", on_prediction=True)
