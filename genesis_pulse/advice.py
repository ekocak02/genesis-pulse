"""Optional advice for a trusted host's current interpretation deferral."""

import hashlib
import json
import re
from collections.abc import Callable
from typing import NamedTuple


class AdviceRequest(NamedTuple):
    """Versioned, immutable data that the host has approved for the provider."""

    schema_version: int
    request_id: str
    event_id: str
    revision: int
    policy_version: int
    summary: str
    question: str
    options: tuple[str, ...]


_SCHEMA_VERSION = 1
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_EVENT_IDS = ("project", "source", "epoch", "event_id")
_CONTEXT_FIELDS = {*_EVENT_IDS, "revision", "policy_version", "summary", "question", "options"}
_REPLY_FIELDS = {"schema_version", "request_id", "option", "evaluator_version"}


def _valid_id(value: object) -> bool:
    return type(value) is str and _ID.fullmatch(value) is not None


def _build_request(context: object) -> AdviceRequest | None:
    if type(context) is not dict:
        return None
    context = context.copy()
    if context.keys() != _CONTEXT_FIELDS or any(type(field) is not str for field in context):
        return None
    if not all(_valid_id(context[field]) for field in _EVENT_IDS):
        return None
    revision, policy_version = context["revision"], context["policy_version"]
    if not all(type(value) is int and value > 0 for value in (revision, policy_version)):
        return None
    summary, question = context["summary"], context["question"]
    if not all(type(value) is str and value.strip() for value in (summary, question)):
        return None
    if type(context["options"]) is not list:
        return None
    options = tuple(context["options"])
    if not options or not all(_valid_id(option) for option in options):
        return None
    if len(set(options)) != len(options):
        return None

    binding = {**context, "options": options, "schema_version": _SCHEMA_VERSION}
    try:
        encoded = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("ascii")
    except ValueError:
        return None
    request_id = hashlib.sha256(encoded).hexdigest()
    return AdviceRequest(
        _SCHEMA_VERSION, request_id, context["event_id"], revision, policy_version,
        summary, question, options,
    )


def _parse_reply(reply: object, request: AdviceRequest) -> dict | None:
    if type(reply) is not dict:
        return None
    reply = reply.copy()
    if any(type(field) is not str for field in reply):
        return None
    if not _REPLY_FIELDS <= reply.keys() <= (_REPLY_FIELDS | {"score"}):
        return None
    if type(reply["schema_version"]) is not int or reply["schema_version"] != request.schema_version:
        return None
    if type(reply["request_id"]) is not str or reply["request_id"] != request.request_id:
        return None
    option = reply["option"]
    if option is not None and (type(option) is not str or option not in request.options):
        return None
    if not _valid_id(reply["evaluator_version"]):
        return None
    if "score" in reply:
        score = reply["score"]
        if type(score) not in (int, float) or not 0 <= score <= 1:
            return None
    return {"status": "abstained" if option is None else "suggested", **reply}


def consult(
    decision: object,
    context: object,
    provider: Callable[[AdviceRequest], dict] | None = None,
) -> dict:
    """Return an advisory outcome while leaving the PULSE decision intact.

    The trusted host supplies the current decision and context for the same
    event. A provider may report a timeout by raising TimeoutError.
    """
    if type(decision) is not dict or (
        decision.get("decision"), decision.get("reason"), decision.get("action")
    ) != ("DEFER", "needs_interpretation", "interpret"):
        return {"status": "not_applicable", "reason": "not_eligible"}
    if provider is None:
        return {"status": "fallback", "reason": "no_provider"}
    request = _build_request(context)
    if request is None:
        return {"status": "fallback", "reason": "invalid_context"}
    try:
        reply = provider(request)
    except TimeoutError:
        return {"status": "fallback", "reason": "provider_timeout"}
    except Exception:
        return {"status": "fallback", "reason": "provider_error"}
    result = _parse_reply(reply, request)
    if result is None:
        return {"status": "fallback", "reason": "invalid_reply"}
    return result
