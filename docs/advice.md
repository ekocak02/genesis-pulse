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

## SystemOne and Jev

Both adapters use a callable supplied by the host. This offline example reuses
`decision` and `context` from above to ask whether a buyer should review the notice.

```python
from genesis_pulse.providers import SystemOneProvider

criteria = {
    "REVIEW": "The change may affect an open quote.",
    "IGNORE": "The change has no bearing on open quotes.",
    "ABSTAIN": "The notice gives too little information to tell.",
}
notice = dict(context, question="Should a buyer review this notice?", options=list(criteria))


def fake_post(body):
    assert body["state"]["notice"] == notice["summary"]
    assert body["questions"]["impact"]["criteria"] == criteria
    probabilities = {"REVIEW": 0.70, "IGNORE": 0.20, "ABSTAIN": 0.10}
    return {"answers": {"impact": {"choice": "REVIEW", "probabilities": probabilities}}}


provider = SystemOneProvider(
    fake_post, criteria=criteria, evaluator_version="demo-1", review_threshold=0.70
)
result = consult(decision, notice, provider)
assert result["status"] == "suggested" and result["option"] == "REVIEW"
```

For a [Jev (TypeSafe AI) compatible SystemOne endpoint](https://lmstudio.ai/docs/developer/jev-compat/systemone),
the host supplies `post(body)` to send `POST /v1/systemone` and return a decoded
dictionary. The host adds `model` if the server requires it. The adapter puts
the summary in `state.notice` and the choice question in `questions.impact`.
The criteria keys must match the options.

If the host already has a Jev model, use
`JevProvider(model.decide, evaluator_version="demo-1", review_threshold=0.70)`
from `genesis_pulse.providers`. It calls
`decide(summary, question, options=list(options), qtype="choice")` and expects
`answer` and `probabilities` in the returned dictionary.

Both adapters require a probability for each option and a total near 1. The
selected option must have the highest probability. Tied winners yield
`abstained`. A losing choice or invalid distribution yields `fallback`.

Both adapters default to `review_threshold=None`. In this example, a winning
`REVIEW` needs a score of at least 0.70. Below that score the adapter abstains.
The cutoff applies only to `REVIEW`, and the host chooses it for its own use case.
`ABSTAIN` always yields an abstention. Neither adapter changes the underlying
`DEFER` decision or initiates a review.

### Retaining scores for later calibration

The normalized advice alone cannot reconstruct a different review cutoff.
For example, a winning `REVIEW` scored 0.69 and a winning `ABSTAIN` scored
0.69 both abstain at a cutoff of 0.70. At 0.65 only the former would suggest
review. A winning `IGNORE` is independent of that cutoff.

A host that chooses to retain these data can supply `on_prediction` to either
adapter. The callback receives a fresh dictionary after the choice and its
entire probability distribution pass validation, including for ties and
abstentions. It contains `schema_version`, `request_id`, `evaluator_version`,
`choice` (the provider's selected option before normalization), `probabilities`
(a copy), and `review_threshold` (or `None`). The ordinary advisory reply is
unchanged.

```python
predictions = []  # Replace with host-controlled storage if retention is needed.
provider = SystemOneProvider(
    fake_post, criteria=criteria, evaluator_version="demo-1", review_threshold=0.70,
    on_prediction=predictions.append,
)
result = consult(decision, notice, provider)
assert predictions[-1]["request_id"] == result["request_id"]
```

Retention is off by default. The adapter does not write data to disk or log
the prediction. The host owns any retention, access, and linkage to the
evaluation outcome and policy, as well as freshness and authority checks
before using advice. Keep the callback synchronous and bounded. If it raises
an exception, `consult` follows the normal provider-failure behavior.
Recalibration can evaluate alternative cutoffs in shadow mode using retained
choices and probabilities. Actual changes to priority, deadline, and review
eligibility remain subject to the host's current policy and engine gates.
