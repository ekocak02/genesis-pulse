"""Required Nexus integration gate using only installed, offline-built wheels."""

from hashlib import sha256
from importlib.metadata import version
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1]
NEXUS_COMMIT = "5e526c488ecb1002ebab515d27c76f98ae01bc1c"
UV = ["uv", "--offline", "--no-cache", "--no-config", "--no-python-downloads"]
REQUIRED_TESTS = (
    "test_nexus.Review.test_assignment_modified",
    "test_nexus.Review.test_bad_ticket",
    "test_nexus.Review.test_conflicting_initial_plan",
    "test_nexus.Review.test_cross_generation",
    "test_nexus.Review.test_delayed_entry",
    "test_nexus.Review.test_enclosing_gate",
    "test_nexus.Review.test_external_decision_after_entry",
    "test_nexus.Review.test_external_entry_at_boundary",
    "test_nexus.Review.test_fractional_time",
    "test_nexus.Review.test_gap",
    "test_nexus.Review.test_intent_only",
    "test_nexus.Review.test_kill_after_claim",
    "test_nexus.Review.test_kill_after_decision",
    "test_nexus.Review.test_kill_after_start",
    "test_nexus.Review.test_kill_after_verdict_receipt",
    "test_nexus.Review.test_lease_at_decision",
    "test_nexus.Review.test_lease_expires_during_reconcile",
    "test_nexus.Review.test_locked_missing_and_wrong_ledger",
    "test_nexus.Review.test_lost_response",
    "test_nexus.Review.test_modified_policy_and_budget",
    "test_nexus.Review.test_pre_intent_kill",
    "test_nexus.Review.test_process_cancel",
    "test_nexus.Review.test_process_stop",
    "test_nexus.Review.test_producer_and_nonexclusive",
    "test_nexus.Review.test_read_only_snapshot",
    "test_nexus.Review.test_reject",
    "test_nexus.Review.test_review",
    "test_nexus.Review.test_revision_changes_before_decision",
    "test_nexus.Review.test_revoked_before_entry",
    "test_nexus.Review.test_revoked_in_worker",
    "test_nexus.Review.test_revoked_nexus_capability",
    "test_nexus.Review.test_stale_before_dispatch",
    "test_nexus.Review.test_stop",
    "test_nexus.Review.test_wall_clock",
)


def test_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


def verify_installed():
    import genesis_nexus
    import genesis_pulse

    for module, package in ((genesis_nexus, "genesis-nexus"), (genesis_pulse, "genesis-pulse")):
        origin = Path(module.__file__).resolve()
        if not origin.is_relative_to(Path(sys.prefix).resolve()) or version(package) != "0.1.0":
            raise SystemExit(f"Unexpected {package} installation: {origin}")
        print(f"{package} {version(package)}: {origin}", flush=True)

    suite = unittest.defaultTestLoader.discover(str(Path.cwd() / "tests"), pattern="test_nexus.py")
    actual = tuple(sorted(test_ids(suite)))
    if actual != REQUIRED_TESTS:
        raise SystemExit(f"Required test IDs differ: missing={set(REQUIRED_TESTS) - set(actual)}; "
                         f"unexpected={set(actual) - set(REQUIRED_TESTS)}")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if (not result.wasSuccessful() or result.testsRun != len(REQUIRED_TESTS)
            or result.skipped or result.expectedFailures or result.unexpectedSuccesses):
        raise SystemExit("Required Nexus tests must all pass without skips or expected failures")

    output = subprocess.check_output([sys.executable, "-I", "-B", "review.py"], text=True)
    if output.splitlines() != ["completed", "source accepted", "review accepted"]:
        raise SystemExit(f"Unexpected review demo: {output!r}")
    print(output, end="")
    print(f"Required Nexus integration: {result.testsRun}/{len(REQUIRED_TESTS)}, no skips")


def git(source, *args):
    return subprocess.check_output(["git", "-C", source, *args], text=True).strip()


def main(nexus):
    if git(nexus, "rev-parse", "HEAD") != NEXUS_COMMIT or git(nexus, "status", "--porcelain"):
        raise SystemExit(f"Nexus must be a clean checkout of {NEXUS_COMMIT}")
    print(f"Nexus commit: {NEXUS_COMMIT}", flush=True)
    print(f"Pulse commit: {git(SOURCE, 'rev-parse', 'HEAD')}", flush=True)
    print(f"Pulse working tree: {'modified' if git(SOURCE, 'status', '--porcelain') else 'clean'}", flush=True)
    print(f"Python: {sys.version}", flush=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory(prefix="pulse-nexus-") as directory:
        root = Path(directory)
        dist = root / "dist"
        wheels = []
        for project in (nexus, SOURCE):
            output = dist / project.name
            subprocess.run([*UV, "build", "--wheel", "--out-dir", output, project],
                           check=True, cwd=root, env=env)
            wheel, = output.glob("*.whl")
            print(f"SHA256 {sha256(wheel.read_bytes()).hexdigest()} {wheel.name}", flush=True)
            wheels.append(wheel)

        venv = root / "venv"
        python = venv / "bin/python"
        subprocess.run([*UV, "venv", "--python", sys.executable, venv], check=True, cwd=root, env=env)
        subprocess.run([*UV, "pip", "install", "--python", python, "--no-index", "--no-deps", *wheels],
                       check=True, cwd=root, env=env)
        (root / "tests").mkdir()
        shutil.copyfile(SOURCE / "tests/test_nexus.py", root / "tests/test_nexus.py")
        shutil.copyfile(SOURCE / "examples/review.py", root / "review.py")
        subprocess.run([python, "-I", "-B", __file__, "--installed"], check=True, cwd=root, env=env)


if __name__ == "__main__":
    if sys.argv[1:] == ["--installed"]:
        verify_installed()
    elif len(sys.argv) == 2:
        main(Path(sys.argv[1]).resolve())
    else:
        raise SystemExit("usage: python tests/check_nexus.py /path/to/pinned/genesis-nexus")
