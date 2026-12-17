# Optional advice

PULSE 0.1.0 runs with no advice provider. A trusted host can call
`genesis_pulse.advice.consult(decision, context, provider=None)` after it has
evaluated a current event. Only `DEFER` with reason `needs_interpretation` and
action `interpret` is eligible. For decisions such as `REQUEST`, `UNKNOWN`, or
`WAIT`, the provider is skipped.

The host checks current control and policy before invoking a provider. It
provides a plain context object with `project`, `source`, `epoch`,
`event_id`, `revision`, `policy_version`, `summary`, `question`, and `options`.
Identifiers contain 1–128 ASCII letters, digits, dots, underscores, or hyphens.
Versions and revisions are positive integers. The summary and question are
nonblank strings approved by the host. Options are a nonempty list of unique
identifiers. The host links the context to the same event and policy version
as the current rule decision.

A callable receives an immutable `AdviceRequest` with schema version `1`, a
request ID, the event ID, revision, policy version, summary, question, and an
immutable tuple of options. The request ID binds these fields to the project,
source, and epoch. Supply only the information needed to ask the question.
Keep raw history, credentials, target handles, and command authority with the
host.

```python
from genesis_pulse.advice import consult


def synthetic_provider(request):
    return {
        "schema_version": 1,
        "request_id": request.request_id,
        "option": "current_quotes",
        "evaluator_version": "fake-1",
    }


# In use, take this decision from the current tick or simulation.
decision = {"decision": "DEFER", "reason": "needs_interpretation", "action": "interpret"}
context = {
    "project": "procurement",
    "source": "suppliers",
    "epoch": "first",
    "event_id": "notice-17",
    "revision": 2,
    "policy_version": 3,
    "summary": "Supplier updates the minimum order quantity for catalog stock.",
    "question": "Which quotes might be affected?",
    "options": ["current_quotes", "future_quotes"],
}
outcome = consult(decision, context, synthetic_provider)
assert outcome["status"] == "suggested"
```

The reply must echo the schema version and request ID. The option must be an
allowed identifier or `None` to abstain. The evaluator version is a valid
identifier. A reply may also include a score between 0 and 1. The score is
provider metadata. `consult` returns validated replies with status `suggested`
or `abstained`. Ineligible decisions yield `not_applicable`. An absent
provider, invalid context, invalid or stale reply, timeout, or provider error
yields `fallback` with a reason.

The engine's deferral remains the visible signal for review. The host can
display an advisory outcome alongside it. The engine continues to enforce
evidence, policy, budget, and stop checks through its normal entry points.
Advice makes no engine or target calls and writes no records. The host owns
provider selection, execution limits, and a freshness check before displaying
or otherwise using a result. A provider can report its deadline by raising
`TimeoutError`. The interface creates no worker or timer.
