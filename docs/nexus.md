# Local review host

The optional `genesis_pulse.nexus.NexusTarget` integrates a single trusted Linux
application with genesis-nexus 0.1.0, SQLite schema 1. It handles submitted
candidates only. From the source tree with an adjacent NEXUS checkout run

```sh
PYTHONPATH=.:../genesis-nexus python3 -B examples/review.py
PYTHONPATH=.:../genesis-nexus python3 -B -m unittest discover -s tests -p test_nexus.py
```

For the required integration gate, use a clean NEXUS checkout at
`5e526c488ecb1002ebab515d27c76f98ae01bc1c` and `uv` 0.12.19:

```sh
python3 -B tests/check_nexus.py ../genesis-nexus
```

The gate builds both wheels offline, prints their SHA-256 digests and source
commits, and installs them into a temporary isolated environment. Every named
adapter test must pass without skips, followed by a successful review demo.
CI runs the same gate with the triggering PULSE commit and pinned NEXUS commit
on Python 3.12 and 3.14. The regular standalone test and package checks remain
available without NEXUS.

The example uses temporary files, a synthetic clock and two registered local
identities. It records a real assignment, application entry, source decision
and closure. No remote worker, unattended scheduler or delivery is involved.

## Trust and coverage

Only pass `exclusive=True` if all processes serialize **every** relevant write
through `with pulse.gate():` on the same PULSE database. This includes NEXUS
construction, permission changes, registrations, other reviews, configuration,
clock handling and recovery. Reenter with the same Pulse instance and thread.
Use one host clock for both ledgers. Use a protected local directory and keep
the lock file in place. Direct NEXUS clients bypass this advisory lock. If
other writers cannot cooperate, keep the deployment observational.

The application authenticates the reviewer and maps real people to distinct
IDs, binds the correct local callback, reserves the `pulse-` task prefix and
source review reasons with that prefix, and provides a side-effect-free,
current `permitted()` predicate. A request supplies no authority. Use short
synchronous checks only. A stop can invalidate an in-flight
verdict. It cannot interrupt a callback that already entered.
A remote revocation cannot be made atomic by this adapter.

Pair a stable source ID with a generation string (`epoch`) bound by the host
to the actual ledger. Persist and verify that binding before reopening.
Never silently recreate a missing NEXUS database on restart. Its constructor
can create files and observe the clock. The adapter also checks device and
inode during a session. The throwaway example uses these as its generation.
They cannot detect in-place restoration or inode reuse. After rollback,
restoration or replacement require a new trusted generation and explicitly
reconcile outstanding work against the original ledger.

`submission(task)` reads the current source finish. `view(event)` and
`lookup(key,event)` open read-only SQLite snapshots without NEXUS status or
history calls. This version assumes a trusted, append-only, unpruned NEXUS
ledger with complete local visibility and no backdated entries. It checks
project, schema, consecutive event positions, clock and candidate binding.
It scans the event ledger, so it suits small local deployments. Sequence
continuity alone cannot prove that every reviewer recorded entry. Every
review path must append `review.started` on the **source** task with integer
`revision` at real application entry, under the same gate. Without that
guarantee the host must supply unknown coverage. Occurrences round up to
whole seconds, coverage rounds down. A submission can become eligible up to
one second later. A failed read supplies no actionable view.

## Lifecycle and recovery

1. Ingest the source event. Tick with a fresh view under the gate. Call
   `host.dispatch(key)` for a pending request. This commits a PULSE intent
   before the NEXUS plan. The plan binds the exact event and reviewer.
2. After acknowledgement call `host.claim(key)`. Granting a ticket does
   not record entry. Call `host.run(key, ticket, reviewer_function)` at the
   authenticated reviewer boundary **outside** any enclosing gate. This
   method acquires the gate for entry, releases it during the callback,
   then reacquires it for the decision. The function takes the candidate dict
   and returns a boolean. Keep it local and free of side effects.
3. Entry checks the current candidate, independent identity, host permission,
   live policy, control state, budget reservation, assignment and lease.
   NEXUS commits entry before the callback. The host rechecks before writing
   the conditional source decision and excludes only its own recorded start
   from the policy evaluation. The adapter wraps the NEXUS 0.1.0 review
   transaction on a private copy of the handle to check the assignment
   ticket and fence lease expiry in the same commit as the source decision.
   It submits the verdict to the review task and
   accepts the receipt, even for a rejected candidate.
4. After lost response use `pulse.reconcile(key, host)` to read back the
   original plan and current assignment. The optional `started_at` read
   supplies actual entry time for the PULSE delay calculation. Never resubmit after uncertain
   delivery. Missing records remain unknown. Conflicting evidence requires
   manual investigation. Resume a verified unclaimed acknowledgement with
   `claim` if still authorized.
5. After a failed run, revocation or crash, establish worker quiescence.
   Use `host.recover(key)` to abandon a matching stranded assignment and
   reconcile. This explicitly cancels pending, running or unfinished review
   tasks, retaining any durable start. A verified source decision still
   counts as completed when its assignment needed cancellation. No callback
   or decision is replayed. An interrupted start alone cannot prove that the
   callback ran. The source may still need a human decision. Conflicts
   and inaccessible targets are never cancelled speculatively.

Separate SQLite commits leave observable interruption points. This protocol
provides local reconciliation, without guarantees for external effects,
disk loss or writers outside the gate.
