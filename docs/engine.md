# Pulse ledger and host contract

Use a private, local Linux directory and one SQLite file per project and mode.
Keep the sibling `.lock` file in place. The host owns the directory, clock,
policy, event authenticity, source ordering and target permissions. All writers,
including any process changing those external records, must cooperate. If that
cannot be guaranteed, use shadow mode. Never copy, restore over or relink an
active ledger, fork with the gate held, or use a network filesystem.

## One pass

`Pulse(path, project, mode="active", clock=time.time)` creates or reopens
a ledger. The clock returns UTC epoch seconds, rounded down for comparisons.
`readonly=True` opens an existing ledger without creating any files. Methods
open short-lived connections. No service, timer or target runs in the background.

1. Call `configure(policy(...))` to customize defaults before ingestion. The first
   version may be 1 on an empty ledger. Subsequent versions must increase.
2. `ingest(event)` returns an intent key. `ingest_many(events)` is atomic.
   Source, epoch and event ID identify a receipt. The sequence position must
   also be unique in that stream. Exact replay does nothing. A changed semantic
   fingerprint under the same key raises ValueError. A new epoch may refresh
   an open intent, preserving its original occurrence time and budget ticket.
   The host must reject obsolete generations. Newer revisions supersede older
   ones within the same source, task and kind. A scheduled task ID represents
   one immutable occurrence. Give the next occurrence its own task ID.
3. Call `tick({key: view})` or `tick()` when due. Pass fresh views for work that
   needs source evidence. The host attests a contiguous verified position, event
   time coverage and current state. A gap, missing view or stale snapshot cannot
   authorize action. Passing a new view wakes an intent before its retry. Omitting
   a key leaves sleeping work alone. Pass an explicit null for a known outage.
   Source retries use 60, 300 and then 900 seconds, bounded by expiry.
4. Tick returns changed decisions and due retries in ingestion order. An unchanged
   request can acquire newer coverage without emitting a duplicate. Check
   `pending()` for all outstanding active REQUEST keys, including after a restart.
   They still need fresh authorization. Drive the next wakeup from
   `status()["next_at"]` and any earlier host events. An eligible request remains
   recorded until dispatch, invalidation, supersession or expiry.
5. `simulate(views)` predicts a tick on the same snapshot, including the ledger's
   clock high water, without writing or calling a target. A separate shadow
   ledger can retain predictions and simulated spending. It has no active
   budget usage, dispatch, target lookup or pending work.

Each first REQUEST consumes a permanent numbered ticket against the project's
lifetime limit. The same key retains that ticket across restarts, source loss
and policy changes. Lowering the limit blocks higher-numbered tickets even at
worker entry. Increasing it permits a fresh check. Policy and control changes
invalidate pending eligibility. `control("pause")` suspends new work until
`resume` and a new tick. `disable` permanently disables new work in this ledger.
`stop` is terminal and can also follow disable. These operations leave existing
target work available for inspection and explicit recovery.

## Dispatch and recovery

Hold `with pulse.gate():` across reading the source, checking host permissions and
calling `pulse.dispatch(key, view, target)`. All Pulse writers use the same
advisory file lock. Nest on the same instance and thread. Control operations
serialize with dispatch, so use bounded synchronous targets. A stop cannot
interrupt an already executing target call. Keep worker computation outside
the gate and verify again before accepting a result.

Pulse rechecks the current decision and commits `sending` before calling
`target.submit(key, event)`. SQLite holds no write transaction during target
calls. A return value of `acknowledged` confirms target acceptance only.
The host must check ownership, authorization, candidate revision and
`pulse.authorize(key, fresh_view)` under the gate at worker entry and before
applying a decision. Authorization accepts acknowledged or started targets
and a sending intent only within its own live submit callback. An already
started worker must prove its own entry before excluding it from that view.

A crash or ambiguous response leaves `sending` or `unknown`. Use
`pulse.reconcile(key, target)` to read `target.lookup(key, event)` with the
same identity. Supported states are acknowledged, started, completed, cancelled,
conflict and unknown. A lookup exception or malformed reply means unknown.
There is no automatic retry of submit, including when no target can be found.
An optional read-only `target.started_at(key, event)` can attach verified entry
time to started, completed or cancelled results. Missing metadata leaves the
lookup verdict intact. Conflicting times require investigation. The host owns
cleanup. See the [Nexus integration](nexus.md).

## Inspection

`status()` gives counts, blockers, oldest unknown timestamp, next wake,
control, last observed view and last verified decision coverage. Use
`explain(key)` for per-intent event, policy, ticket, evidence and transition
history. `missed_checks` counts scheduled occurrences whose first check at or
after the deadline ran late, once each, including expired occurrences. It
does not infer recurring intervals. The durable clock high water advances
with mutations. Unchanged idle polls advance only the in-process clock
guard. A backwards clock blocks new authority until it catches up.
