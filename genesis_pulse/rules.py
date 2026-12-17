"""Validate Pulse records and evaluate a single event against trusted evidence."""

from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_MAX_INT = 2**63 - 1
_MAX_TIME = 253_402_300_799  # Last UTC second representable by datetime.
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_EVENT_FIELDS = frozenset({
    "project", "source", "epoch", "seq", "event_id", "task", "revision", "kind", "at", "payload",
})
_KEY_FIELDS = ("project", "source", "task", "revision", "kind")
_TRANSPORT_FIELDS = frozenset({"event_id", "epoch", "seq"})
_VIEW_FIELDS = frozenset({"epoch", "through", "position", "as_of", "state", "revision"})
_VIEW_FLAGS = frozenset({"stable", "gap", "retracted", "gpu"})
_VIEW_OPTIONAL = _VIEW_FLAGS | {"started", "digest"}
_STATES = ("waiting", "started", "decided", "cancelled", "current")
_PAYLOAD_FIELDS = {
    "submitted": frozenset({"digest"}),
    "scheduled": frozenset({"due"}),
    "price": frozenset({"old", "new", "currency", "sku"}),
    "text": frozenset({"text"}),
}
_ACTIONS = {
    "submitted": "inspect_review_delay",
    "scheduled": "check",
    "price": "reprice",
    "text": "interpret",
}
_DEFAULT_POLICY = {
    "version": 1,
    "delay": 900,
    "threshold_pct": 10,
    "budget": 100,
    "window_start": 0,
    "window_end": 1440,
    "timezone": "UTC",
    "max_age": 86_400,
    "allowed": True,
    "requires_gpu": False,
}
_RETRY = 60


def _check_fields(value, required, optional=frozenset()):
    if type(value) is not dict:
        raise ValueError("expected a JSON object")
    fields = value.keys()
    if not required <= fields or not fields <= required | optional:
        raise ValueError("missing or unexpected object fields")


def _check_integer(value, field, minimum=0, maximum=_MAX_INT):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer between {minimum} and {maximum}")


def _check_time(value, field):
    _check_integer(value, field, maximum=_MAX_TIME)


def _check_bool(value, field):
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")


def _check_identifier(value, field):
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError(f"{field} must be a safe ASCII identifier")


def _check_digest(value):
    if type(value) is not str or not _DIGEST.fullmatch(value):
        raise ValueError("digest must be 64 lowercase hexadecimal characters")


def _check_string(value, field):
    if type(value) is not str:
        raise ValueError(f"{field} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise ValueError(f"{field} must contain valid Unicode") from error


def validate_event(event):
    """Validate a transport event and its exact kind-specific payload."""
    _check_fields(event, _EVENT_FIELDS, {"caused_by"})
    for field in ("project", "source", "epoch", "event_id", "task"):
        _check_identifier(event[field], field)
    if "caused_by" in event:
        _check_identifier(event["caused_by"], "caused_by")
    _check_integer(event["seq"], "seq", minimum=1)
    _check_integer(event["revision"], "revision", minimum=1)
    _check_time(event["at"], "at")

    kind = event["kind"]
    if type(kind) is not str or kind not in _PAYLOAD_FIELDS:
        raise ValueError("unknown event kind")
    payload = event["payload"]
    _check_fields(payload, _PAYLOAD_FIELDS[kind])
    if kind == "submitted":
        _check_digest(payload["digest"])
    elif kind == "scheduled":
        _check_time(payload["due"], "due")
        if payload["due"] < event["at"]:
            raise ValueError("scheduled due must be at or after at")
    elif kind == "price":
        _check_integer(payload["old"], "old", minimum=1)
        _check_integer(payload["new"], "new", minimum=1)
        _check_identifier(payload["sku"], "sku")
        if type(payload["currency"]) is not str or payload["currency"] != "USD":
            raise ValueError("currency must be USD")
    else:
        _check_string(payload["text"], "text")


def validate_view(view):
    """Validate a trusted host's coverage and current-state attestation."""
    if view is None:
        return
    _check_fields(view, _VIEW_FIELDS, _VIEW_OPTIONAL)
    _check_identifier(view["epoch"], "epoch")
    _check_integer(view["position"], "position")
    _check_integer(view["revision"], "revision")
    _check_time(view["through"], "through")
    _check_time(view["as_of"], "as_of")
    if type(view["state"]) is not str or view["state"] not in _STATES:
        raise ValueError("unknown view state")
    if "started" in view:
        _check_time(view["started"], "started")
    if "digest" in view:
        _check_digest(view["digest"])
    for field in view.keys() & _VIEW_FLAGS:
        _check_bool(view[field], field)


def _get_zone(name):
    if name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, UnicodeError) as error:
        raise ValueError("timezone must be a supported IANA time zone") from error


def validate_policy(policy):
    """Validate a complete policy record."""
    _check_fields(policy, _DEFAULT_POLICY.keys())
    _check_integer(policy["version"], "version", minimum=1)
    for field in ("budget", "threshold_pct"):
        _check_integer(policy[field], field)
    for field in ("delay", "max_age"):
        _check_time(policy[field], field)
    start, end = policy["window_start"], policy["window_end"]
    _check_integer(start, "window_start", maximum=1439)
    _check_integer(end, "window_end", maximum=1440)
    if start == end:
        raise ValueError("window_start must differ from window_end")
    _check_string(policy["timezone"], "timezone")
    _get_zone(policy["timezone"])
    _check_bool(policy["allowed"], "allowed")
    _check_bool(policy["requires_gpu"], "requires_gpu")


def policy(**overrides):
    """Return an independent, validated policy with optional overrides."""
    result = {**_DEFAULT_POLICY, **overrides}
    validate_policy(result)
    return result


def _hash(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return sha256(encoded.encode("ascii")).hexdigest()


def key(event):
    """Return the intent identity, independent of transport and policy."""
    validate_event(event)
    return _hash([event[field] for field in _KEY_FIELDS])


def fingerprint(event):
    """Hash the semantic content, including occurrence time and causality."""
    validate_event(event)
    return _hash({field: value for field, value in event.items() if field not in _TRANSPORT_FIELDS})


def _view_problem(event, view, now, covered_through):
    if view is None:
        return "missing_view"
    if view["epoch"] != event["epoch"]:
        return "epoch_mismatch"
    if view.get("gap"):
        return "source_gap"
    if view.get("retracted"):
        return "retracted_evidence"
    if max(view["as_of"], view["through"], view.get("started", 0)) > now:
        return "future_evidence"
    if view["as_of"] != now:
        return "stale_snapshot"
    if view["position"] < event["seq"]:
        return "insufficient_position"
    if view["through"] < covered_through:
        return "insufficient_coverage"
    if view["revision"] < event["revision"]:
        return "revision_behind"
    return None


def _inside_window(minute, start, end):
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _local_time(timestamp, zone):
    try:
        return datetime.fromtimestamp(timestamp, zone)
    except (OverflowError, ValueError) as error:
        raise ValueError("time is outside the calendar range for this zone") from error


def _offset_change(zone, before, after, old_offset):
    """Find the first changed offset within a minute of real time."""
    while after - before > 1:
        middle = (before + after) // 2
        if _local_time(middle, zone).utcoffset() == old_offset:
            before = middle
        else:
            after = middle
    return after


@lru_cache(maxsize=1024)
def _next_window(now, start, end, zone_name, stop):
    """Return the earliest real second in a local window, capped at stop."""
    if start == 0 and end == 1440:
        return now
    if zone_name == "UTC":
        seconds = now % 86_400
        if _inside_window(seconds // 60, start, end):
            return now
        return min(stop, now + (start * 60 - seconds) % 86_400)

    zone = _get_zone(zone_name)
    current = now
    local = _local_time(current, zone)
    while current < stop:
        if _inside_window(local.hour * 60 + local.minute, start, end):
            return current
        # Inspect the last eligible second if it falls inside this minute.
        boundary = min(stop - 1, current + 60 - local.second)
        if boundary == current:
            break
        following = _local_time(boundary, zone)
        if following.utcoffset() != local.utcoffset():
            boundary = _offset_change(zone, current, boundary, local.utcoffset())
            following = _local_time(boundary, zone)
        current, local = boundary, following
    return stop


def decide(event, view, policy, now):
    """Evaluate one event without writing state, reserving budget or sending work."""
    validate_event(event)
    validate_view(view)
    validate_policy(policy)
    _check_time(now, "now")

    kind = event["kind"]
    payload = event["payload"]
    due = event["at"]
    if kind == "scheduled":
        due = payload["due"]
    elif kind == "submitted":
        due += policy["delay"]
    expired_at = due + policy["max_age"] + 1

    def result(decision, reason, next_at=None, **details):
        return {
            "decision": decision, "reason": reason, "due": due, "next_at": next_at,
            "action": _ACTIONS[kind], **details,
        }

    def unknown(reason):
        if now >= expired_at:
            return result("EXPIRED", "max_age_exceeded")
        return result("UNKNOWN", reason, min(now + _RETRY, expired_at))

    if "caused_by" in event:
        return result("SUPPRESS", "self_generated")
    if event["at"] > now:
        return unknown("future_event")
    if now < due:
        return result("WAIT", "not_due", due)

    if kind != "scheduled":
        problem = _view_problem(event, view, now, due)
        if problem:
            return unknown(problem)
        state = view["state"]
        if view["revision"] > event["revision"]:
            return result("CLOSE", "revision_advanced")
        if kind == "submitted":
            digest = view.get("digest")
            if (digest is not None or state == "waiting") and digest != payload["digest"]:
                return unknown("digest_mismatch")
        if state == "cancelled":
            return result("CLOSE", "cancelled")
        if kind == "submitted":
            started = view.get("started")
            if started is not None and started < event["at"]:
                return unknown("invalid_start_time")
            if state in ("started", "decided"):
                if started is None:
                    return result("CLOSE", "review_start_time_unknown")
                reason = "review_started_timely" if started <= due else "review_started_late"
                return result("CLOSE", reason, started=started, overdue=max(0, started - due))
            if state != "waiting" or started is not None:
                return unknown("inconsistent_state")
        elif state != "current":
            return unknown("inconsistent_state")
        elif kind == "price":
            if not view.get("stable"):
                return unknown("unstable_source")
            old, new = payload["old"], payload["new"]
            if new <= old or (new - old) * 100 < old * policy["threshold_pct"]:
                return result("CLOSE", "price_below_threshold")

    if now >= expired_at:
        return result("EXPIRED", "max_age_exceeded")
    retry = min(now + _RETRY, expired_at)
    if not policy["allowed"]:
        return result("DEFER", "policy_disallowed", retry)
    if policy["requires_gpu"]:
        gpu_attested = (
            view is not None and view.get("gpu")
            and (kind != "scheduled" or _view_problem(event, view, now, event["at"]) is None)
        )
        if not gpu_attested:
            return result("DEFER", "gpu_unavailable", retry)
    opening = _next_window(
        now, policy["window_start"], policy["window_end"], policy["timezone"], expired_at,
    )
    if opening > now:
        return result("DEFER", "outside_window", opening)
    if kind == "text":
        return result("DEFER", "needs_interpretation", expired_at)

    reason = {
        "submitted": "review_overdue",
        "scheduled": "scheduled_due",
        "price": "price_threshold_met",
    }[kind]
    return result("REQUEST", reason, overdue=now - due)
