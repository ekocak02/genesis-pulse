"""Evaluate events and examine a local Pulse ledger."""

import argparse
import json
import math
import sqlite3
import sys

from . import Pulse, __version__
from .rules import validate_event, validate_policy


def _reject_nonfinite(value):
    raise ValueError(f"nonfinite JSON number {value}")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _reject_nonfinite(value)
    return number


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _object(value, validate=None):
    try:
        if value == "-":
            value = sys.stdin.read()
        decoded = json.loads(
            value, object_pairs_hook=_unique_object,
            parse_constant=_reject_nonfinite, parse_float=_finite_float,
        )
        if not isinstance(decoded, dict):
            raise ValueError("expected a JSON object")
        if validate is not None:
            validate(decoded)
        return decoded
    except (ValueError, OSError, RecursionError) as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _seconds(value):
    try:
        seconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected nonnegative integer UTC seconds") from error
    if seconds < 0:
        raise argparse.ArgumentTypeError("expected nonnegative integer UTC seconds")
    return seconds


def _configure(pulse, args):
    pulse.configure(args.policy)
    return pulse.status()


def _control(pulse, args):
    pulse.control(args.command)
    return pulse.status()


def _parser():
    parser = argparse.ArgumentParser(
        prog="genesis-pulse",
        description="Evaluate local Pulse events and inspect decisions. Results are JSON.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--db", required=True, metavar="PATH", help="Local SQLite ledger.")
    parser.add_argument("--project", required=True, metavar="ID", help="Project bound to the ledger.")
    parser.add_argument("--mode", required=True, choices=("active", "shadow"), help="Ledger mode.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, execute, *, readonly=False):
        subparser = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        subparser.set_defaults(execute=execute, readonly=readonly)
        return subparser

    ingest = command("ingest", "Record one event and print its key.", lambda p, a: {"key": p.ingest(a.event)})
    ingest.add_argument("event", type=lambda value: _object(value, validate_event), metavar="EVENT_JSON",
                        help="Event object, or - to read it from stdin.")

    configure = command("configure", "Set the policy and print the current status.", _configure)
    configure.add_argument("policy", type=lambda value: _object(value, validate_policy), metavar="POLICY_JSON",
                           help="Full policy object, or - to read it from stdin.")

    tick = command("tick", "Evaluate once and print changed decisions.", lambda p, a: p.tick(a.views))
    simulate = command("simulate", "Evaluate a snapshot without recording decisions.",
                       lambda p, a: p.simulate(a.views), readonly=True)
    for check in (tick, simulate):
        check.add_argument("--views", type=_object, metavar="VIEWS_JSON",
                           help="Verified views keyed by event key, or - to read from stdin.")
    simulate.add_argument("--now", type=_seconds, metavar="SECONDS", help="Override UTC seconds in this simulation.")

    command("status", "Read the ledger status.", lambda p, a: p.status(), readonly=True)
    explain = command("explain", "Read one event and its decision history.",
                      lambda p, a: p.explain(a.key), readonly=True)
    explain.add_argument("key")

    command("pause", "Pause new requests until resumed.", _control)
    command("resume", "Resume a paused ledger.", _control)
    command("disable", "Permanently disable new requests for this ledger.", _control)
    command("stop", "Permanently stop new requests for this ledger.", _control)
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        options = {"mode": args.mode, "readonly": args.readonly}
        if args.command == "simulate" and args.now is not None:
            options["clock"] = lambda: args.now
        pulse = Pulse(args.db, args.project, **options)
        output = json.dumps(args.execute(pulse, args), indent=2, sort_keys=True, allow_nan=False)
    except (ValueError, OSError, sqlite3.Error, RecursionError, OverflowError) as error:
        encoding = sys.stderr.encoding or "utf-8"
        message = str(error).encode(encoding, errors="backslashreplace").decode(encoding)
        print(f"Error: {message}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
