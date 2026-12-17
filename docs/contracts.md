# Pulse core contract v1

Genesis Pulse 0.1.0 records schema `1` in ledger metadata, exposed as `status()["schema"]`. The event and view accept exactly the fields below. A policy's `version` tracks changes to that ledger's rules.

Input timestamps are nonnegative integer Unix seconds in UTC. IDs use 1–128 ASCII letters, digits, dots, underscores, or hyphens. Digests and intent keys use 64 lowercase hexadecimal characters. Integer fields reject booleans.

## Events

The required fields are `project`, `source`, `epoch`, `seq`, `event_id`, `task`, `revision`, `kind`, `at`, and `payload`. `project`, `source`, `epoch`, `event_id`, and `task` are IDs. The sequence position and revision are positive integers. The only optional field, `caused_by`, is an activation ID that makes the event resolve to `SUPPRESS`. Within one source and epoch, both the event ID and sequence position identify a receipt. Exact replay is a no-op.

The examples use one stream and show all four exact payloads. Ingest each object individually or use the Python batch method.

```json
[
  {"project":"demo","source":"feed","epoch":"one","seq":1,"event_id":"delivery-7","task":"delivery","revision":7,"kind":"submitted","at":1000,"payload":{"digest":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}},
  {"project":"demo","source":"feed","epoch":"one","seq":2,"event_id":"reminder-1","task":"check-1900","revision":1,"kind":"scheduled","at":1000,"payload":{"due":1900}},
  {"project":"demo","source":"feed","epoch":"one","seq":3,"event_id":"price-1","task":"quote","revision":1,"kind":"price","at":1900,"payload":{"old":1500,"new":1800,"currency":"USD","sku":"item-1"}},
  {"project":"demo","source":"feed","epoch":"one","seq":4,"event_id":"update-1","task":"supplier","revision":1,"kind":"text","at":1900,"payload":{"text":"The supplier changed its order terms."}}
]
```

| Kind and action | Eligibility at or after the deadline |
| --- | --- |
| `submitted` / `inspect_review_delay` | Due at `at + delay`. A verified waiting revision must have the same digest to request review. A verified start or decision closes the need. A start at the deadline is timely, and a later start closes it as late. |
| `scheduled` / `check` | Due at `payload.due`, which must be at least `at`. Use a distinct task ID for each occurrence. A view is optional unless policy requires a GPU attestation. |
| `price` / `reprice` | Due at `at`. The same revision must be current on a stable source. Both prices are positive whole cents in USD and `sku` is an ID. The new price must exceed the old by at least `threshold_pct` to request repricing. |
| `text` / `interpret` | Due at `at`. The payload is a Unicode string. Verified current text yields `DEFER / needs_interpretation` when policy gates pass. |

A non-scheduled event closes when verified evidence shows cancellation or a newer revision. Invalid source evidence can produce `UNKNOWN` and never authorizes a request. The engine also checks expiry, policy, clock, control, and budget.

## Verified views

A view is `null` or an object. It requires `epoch` (ID), `position` and `revision` (nonnegative integers), `through` and `as_of` (UTC seconds), and `state` (one of `waiting`, `started`, `decided`, `cancelled`, `current`). Optional fields are `started` (UTC seconds), `digest`, and the booleans `stable`, `gap`, `retracted`, and `gpu`.

The host attests a matching epoch, contiguous verified position through at least the event sequence, and event-time coverage through at least the deadline. For a scheduled GPU attestation, coverage must reach at least the event's `at`. The snapshot's `as_of` must equal the evaluation clock. Gaps, retractions, future evidence, and revisions behind the event block verification. An observed review start must fall between submission and evaluation. A matching `started` or `decided` review view without a start timestamp closes with timing unknown.

Pass views as an object keyed by the returned intent keys. At `now = 1900`, the first view below covers the submitted event. The second covers both the price and text examples.

```json
[
  {"epoch":"one","position":4,"revision":7,"through":1900,"as_of":1900,"state":"waiting","digest":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"},
  {"epoch":"one","position":4,"revision":1,"through":1900,"as_of":1900,"state":"current","stable":true}
]
```

## Policy

All fields in the default policy are required.

```json
{
  "version":1,"delay":900,"threshold_pct":10,"budget":100,
  "window_start":0,"window_end":1440,"timezone":"UTC",
  "max_age":86400,"allowed":true,"requires_gpu":false
}
```

`version` is a positive integer. `delay` and `max_age` are nonnegative seconds. An otherwise eligible event stays eligible through `due + max_age`. `threshold_pct` is a nonnegative integer percentage and `budget` is a nonnegative count of lifetime request tickets. The daily window uses local minutes in an IANA time zone, with an inclusive start (0–1439) and exclusive end (0–1440). The bounds must differ and may wrap midnight. `allowed` and `requires_gpu` are booleans.

## Intent decisions and results

An intent key binds `project`, `source`, `task`, `revision`, and `kind`. Replays and policy changes preserve the key. `tick()` and `simulate()` return decision objects with `key`, `decision`, `reason`, `due`, `next_at`, and `action`. The timestamps use UTC seconds, and `next_at` can be null. Decisions can also contain `started` (observed UTC seconds) and `overdue` (nonnegative seconds after the deadline).

The ledger intent adds `event`, `fingerprint`, `state`, `ticket`, `view`, `since`, `retries`, `superseded`, `at`, `policy`, `control`, and `budget_used`. A ticket is a positive integer or null. `since` and `at` are timestamps, and `since` may be null. `explain(key)` also returns `history`, `current_policy`, and `current_control`. A scheduled intent can record `checked_at`. Verified target entry can record `started_at` and a true `started` marker.

| Decision | Local state |
| --- | --- |
| `WAIT` | `waiting` |
| `UNKNOWN` | `unverified` |
| `CLOSE` | `closed` |
| `REQUEST` | `requested` |
| `DEFER` | `deferred` |
| `SUPPRESS` | `suppressed` |
| `EXPIRED` | `expired` |

A fresh intent starts in `new`. Dispatch records `sending` before the target call. The target's `submit(key, event)` and `lookup(key, event)` return one string from the following set.

| Result | Meaning |
| --- | --- |
| `acknowledged` | The target accepted the intent. |
| `started` | Work has begun. |
| `completed` | The target reports completed work. |
| `cancelled` | The target reports cancellation. |
| `conflict` | Available facts disagree. The host investigates. |
| `unknown` | The outcome is unconfirmed. An exception or malformed reply has this result too. |

A lookup may provide verified UTC entry time through the optional `started_at(key, event)` method. Use the [host contract](engine.md) for gating and reconciliation.

At the example clock of `1900`, a first tick with the sample inputs yields the following decisions in event order.

```json
[
  {"decision":"REQUEST","reason":"review_overdue","action":"inspect_review_delay"},
  {"decision":"REQUEST","reason":"scheduled_due","action":"check"},
  {"decision":"REQUEST","reason":"price_threshold_met","action":"reprice"},
  {"decision":"DEFER","reason":"needs_interpretation","action":"interpret"}
]
```
