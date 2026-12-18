# Genesis Pulse

Genesis Pulse is a local event and deadline evaluator for trusted hosts. It stores events, policy, and decisions in a project-bound SQLite ledger and tells the host when another check is due. Python 3.12 or newer is required. The core uses only the standard library.

A host can use Pulse to check whether a submitted revision received timely review, evaluate a one-time scheduled event, or detect a price increase. A `REQUEST` is a local decision the host can act on after checking current authority and evidence. The command line evaluates and records decisions. It has no dispatch command.

## Try a local review deadline

From a checkout, use `python3 -m genesis_pulse` as the command. After installing a local wheel, use `genesis-pulse` from the environment where you installed it. The example below uses the installed command and a disposable ledger.

```sh
(
  set -eu
  work=$(mktemp -d)
  trap 'rm -r -- "$work"' EXIT
  pulse() {
    genesis-pulse --db "$work/pulse.sqlite3" --project demo --mode active "$@"
  }

  at=$(date +%s)
  deadline=$((at + 900))
  digest=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
  key=$(pulse ingest - <<JSON | python3 -c 'import json, sys; print(json.load(sys.stdin)["key"])'
{"project":"demo","source":"review","epoch":"one","seq":1,"event_id":"submission-7","task":"delivery","revision":7,"kind":"submitted","at":$at,"payload":{"digest":"$digest"}}
JSON
  )

  pulse simulate --now "$((deadline - 1))"
  pulse simulate --now "$deadline"
  pulse simulate --now "$deadline" --views - <<JSON
{"$key":{"epoch":"one","through":$deadline,"position":1,"as_of":$deadline,"state":"waiting","revision":7,"digest":"$digest"}}
JSON
  pulse simulate --now "$deadline" --views - <<JSON
{"$key":{"epoch":"one","through":$deadline,"position":1,"as_of":$deadline,"state":"started","revision":7,"started":$deadline,"digest":"$digest"}}
JSON
  pulse status
)
```

The default review delay is 900 seconds. The four simulations produce `WAIT` one second early, `UNKNOWN` at the deadline with missing coverage, `REQUEST` when verified coverage shows the revision is still waiting, and `CLOSE` when review starts at the deadline. The final status still has zero pending requests and zero budget used.

## Run a ledger

Supply `--db PATH --project ID --mode active|shadow` before each command. A ledger binds to one project and mode. Use a separate path for a shadow ledger. Shadow decisions leave the pending count and budget at zero.

| Command | Input and result |
| --- | --- |
| `ingest EVENT_JSON` | Records one event and returns its stable key. Use that key with `explain` and `--views`. |
| `configure POLICY_JSON` | Stores a full policy object and prints status. The Python function `genesis_pulse.policy(version=2, ...)` builds a full object from defaults. |
| `tick [--views VIEWS_JSON]` | Evaluates once using the real clock and prints changed decisions. The host decides when to call it again. |
| `status` | Reads the next check time, open and unknown counts, pending requests, control state, and budget usage. |
| `explain KEY` | Reads the event, policy, decision, and recorded history. |
| `simulate [--now SECONDS] [--views VIEWS_JSON]` | Evaluates a snapshot of an existing ledger without recording decisions. The optional clock is in integer UTC seconds. |
| `pause` / `resume` | Blocks new requests while paused. After resume, call `tick` with current evidence. |
| `disable` / `stop` | Permanently blocks new requests for this ledger. The trusted host owns any cancellation already needed at the target. |

For each JSON argument, use `-` to pass one object on standard input. `--views` maps each event key to its verified source snapshot. The host attests the source epoch, contiguous sequence position, complete-through time, and snapshot time. For an active evaluation, a view's `as_of` must match the tick's clock. A trusted host can coordinate view collection and use the same explicit clock through the Python API. Missing or stale coverage cannot produce a review request. For a one-time `scheduled` event, supply its UTC time in `payload.due`. It can be checked without a source view.

See the [core contract](docs/contracts.md) for exact input fields and decision examples, and the [engine reference](docs/engine.md) for ledger behavior and host obligations. A host can opt into the [Nexus adapter](docs/nexus.md) for task handoff. For decisions that require interpretation, the [advisory interface](docs/advice.md) accepts a custom callable or an [optional SystemOne or Jev adapter](docs/advice.md#systemone-and-jev). Pulse requires no model or provider SDK.

## Local verification

```sh
python3 -B -m unittest discover -s tests -v
python3 -B tests/check_package.py
```

The package check uses local uv 0.12.19 to create a wheel and source distribution, verify the MIT license and reproducible wheel, and run the CLI in a temporary environment outside the checkout. The check runs offline.
