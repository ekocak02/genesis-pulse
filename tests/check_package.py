"""Check the offline build and installed CLI lifecycle on Linux."""

from email.parser import BytesParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile


SOURCE = Path(__file__).resolve().parents[1]
UV = ["uv", "--offline", "--no-cache", "--no-config", "--no-python-downloads"]


def verify_archives(wheel, sdist, root, env):
    source = root / "source"
    with tarfile.open(sdist) as archive:
        archive.extractall(source, filter="data")
    unpacked, = source.iterdir()
    for name in ("LICENSE", "README.md", "SKILL.md", "tests/test_cli.py"):
        assert (unpacked / name).is_file(), name

    rebuild = root / "rebuild"
    subprocess.run([*UV, "build", "--wheel", "--out-dir", rebuild, unpacked], check=True, env=env)
    rebuilt, = rebuild.glob("*.whl")
    assert rebuilt.read_bytes() == wheel.read_bytes(), "wheel rebuilt from the sdist differs"

    with zipfile.ZipFile(wheel) as archive:
        metadata, = (name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        info = BytesParser().parsebytes(archive.read(metadata))
        license_path = metadata.removesuffix("METADATA") + "licenses/LICENSE"
        assert info["Name"] == "genesis-pulse"
        assert info["Version"] == "0.1.0"
        assert info["License-Expression"] == "MIT"
        assert info["License-File"] == "LICENSE"
        assert info.get_all("Requires-Dist") is None
        assert archive.read(license_path) == (SOURCE / "LICENSE").read_bytes()


def verify_readme(root, env):
    readme = (SOURCE / "README.md").read_text()
    demo, = re.findall(r"^## Try a local review deadline\n[^#]*?^```sh\n(.*?)^```$", readme, re.M | re.S)
    output = subprocess.check_output(["sh", "-eu", "-c", demo], cwd=root, env=env, text=True)
    decoded = []
    decoder = json.JSONDecoder()
    while output.strip():
        value, consumed = decoder.raw_decode(output.lstrip())
        decoded.append(value)
        output = output.lstrip()[consumed:]
    wait, unknown, request, close, status = decoded
    assert [check[0]["decision"] for check in (wait, unknown, request, close)] == [
        "WAIT", "UNKNOWN", "REQUEST", "CLOSE",
    ]
    assert status["pending"] == status["budget_used"] == 0


def verify_install(wheel, root, env):
    venv = root / "venv"
    python = venv / "bin/python"
    subprocess.run([*UV, "venv", "--python", sys.executable, venv], check=True, cwd=root, env=env)
    subprocess.run([*UV, "pip", "install", "--python", python, "--no-index", "--no-deps", wheel],
                   check=True, cwd=root, env=env)
    cli = venv / "bin/genesis-pulse"
    assert subprocess.check_output([cli, "--version"], cwd=root, env=env, text=True).strip() == (
        "genesis-pulse 0.1.0"
    )
    verify_readme(root, dict(env, PATH=os.pathsep.join([str(cli.parent), env["PATH"]])))
    prefix = [cli, "--db", "wheel.sqlite3", "--project", "wheel", "--mode", "active"]

    def pulse(*args):
        return json.loads(subprocess.check_output([*prefix, *args], cwd=root, env=env, text=True))

    due = int(time.time()) - 10
    event = {
        "project": "wheel", "source": "smoke", "epoch": "one", "seq": 1,
        "event_id": "schedule-1", "task": "scheduled-check", "revision": 1,
        "kind": "scheduled", "at": due - 5, "payload": {"due": due},
    }
    key = pulse("ingest", json.dumps(event))["key"]
    decision, = pulse("tick")
    assert (decision["key"], decision["decision"]) == (key, "REQUEST")
    assert pulse("explain", key)["decision"] == "REQUEST"
    assert pulse("status")["pending"] == 1

    subprocess.run([*UV, "pip", "uninstall", "--python", python, "genesis-pulse"],
                   check=True, cwd=root, env=env)
    assert not cli.exists()
    subprocess.run([python, "-I", "-c", "import importlib.util; assert importlib.util.find_spec('genesis_pulse') is None"],
                   check=True, cwd=root, env=env)


def main():
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory(prefix="pulse-package-") as directory:
        root = Path(directory)
        output = root / "dist"
        for kind in ("--wheel", "--sdist"):
            subprocess.run([*UV, "build", kind, "--out-dir", output, SOURCE], check=True, cwd=root, env=env)
        wheel, = output.glob("*.whl")
        sdist, = output.glob("*.tar.gz")
        verify_archives(wheel, sdist, root, env)
        verify_install(wheel, root, env)
        print(f"Verified {wheel.name}, {sdist.name}, the README demo, and the installed CLI lifecycle")


if __name__ == "__main__":
    main()
