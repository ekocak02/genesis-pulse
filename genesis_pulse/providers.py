"""Optional choice adapters. Hosts own transport, timeouts and model selection."""

import math

from .advice import AdviceRequest, _valid_id


def _probability(value):
    return type(value) in (float, int) and 0 <= value <= 1


class _ChoiceProvider:
    def __init__(self, evaluator_version, review_threshold, on_prediction):
        if not _valid_id(evaluator_version):
            raise ValueError("invalid evaluator version")
        if review_threshold is not None and not _probability(review_threshold):
            raise ValueError("review_threshold must be between zero and one")
        if on_prediction is not None and not callable(on_prediction):
            raise TypeError("on_prediction must be callable")
        self._version = evaluator_version
        self._threshold = review_threshold
        self._on_prediction = on_prediction

    def _reply(self, request, item, field):
        if type(item) is not dict:
            raise ValueError("expected a choice object")
        option = item.get(field)
        probs = item.get("probabilities")
        if (type(option) is not str or option not in request.options
                or type(probs) is not dict or probs.keys() != set(request.options)
                or any(type(key) is not str for key in probs)
                or not all(_probability(p) for p in probs.values())
                or not math.isclose(math.fsum(probs.values()), 1, abs_tol=1e-4)):
            raise ValueError("invalid choice or probability distribution")
        score = probs[option]
        if score < max(probs.values()):
            raise ValueError("choice is below the highest probability")
        choice = option
        tied = any(p == score for name, p in probs.items() if name != option)
        if tied or option == "ABSTAIN" or (
            option == "REVIEW" and self._threshold is not None and score < self._threshold
        ):
            option = None
        reply = {
            "schema_version": request.schema_version,
            "request_id": request.request_id,
            "evaluator_version": self._version,
            "option": option,
            "score": score,
        }
        if self._on_prediction is not None:
            self._on_prediction({
                "schema_version": request.schema_version,
                "request_id": request.request_id,
                "evaluator_version": self._version,
                "choice": choice,
                "probabilities": probs.copy(),
                "review_threshold": self._threshold,
            })
        return reply


class SystemOneProvider(_ChoiceProvider):
    """Adapt Jev (TypeSafe AI) choice requests over /v1/systemone.

    The host's post(body) may add a model identifier and returns decoded JSON.
    Supply one nonempty criterion per request option, including ABSTAIN if used.
    """

    def __init__(self, post, *, criteria, evaluator_version, review_threshold=None, on_prediction=None):
        super().__init__(evaluator_version, review_threshold, on_prediction)
        if not callable(post):
            raise TypeError("post must be callable")
        if type(criteria) is not dict or not criteria or not all(
            _valid_id(key) and type(text) is str and text.strip() for key, text in criteria.items()
        ):
            raise ValueError("expected criteria mapping option IDs to descriptions")
        self._post = post
        self._criteria = criteria.copy()

    def __call__(self, request: AdviceRequest) -> dict:
        if self._criteria.keys() != set(request.options):
            raise ValueError("criteria must match the requested options")
        question = {
            "type": "choice",
            "instructions": request.question,
            "criteria": {key: self._criteria[key] for key in request.options},
        }
        response = self._post({
            "state": {"notice": request.summary},
            "questions": {"impact": question},
        })
        if type(response) is not dict or type(response.get("answers")) is not dict:
            raise ValueError("expected a SystemOne answers object")
        return self._reply(request, response["answers"].get("impact"), "choice")


class JevProvider(_ChoiceProvider):
    """Adapt a host-owned Jev model's bound decide method."""

    def __init__(self, decide, *, evaluator_version, review_threshold=None, on_prediction=None):
        super().__init__(evaluator_version, review_threshold, on_prediction)
        if not callable(decide):
            raise TypeError("decide must be callable")
        self._decide = decide

    def __call__(self, request: AdviceRequest) -> dict:
        response = self._decide(
            request.summary, request.question, options=list(request.options), qtype="choice"
        )
        return self._reply(request, response, "answer")
