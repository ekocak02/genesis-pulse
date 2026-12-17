"""A local, explicitly authorized synthetic review. No external delivery."""
from pathlib import Path
from tempfile import TemporaryDirectory

from genesis_nexus import Nexus
from genesis_pulse import Pulse
from genesis_pulse.nexus import NexusTarget


def review(candidate):
    return candidate["price_cents"] == 2400


def main(root):
    now = 36_000
    def clock():
        return now

    pulse = Pulse(root / "pulse.db", "lab", clock=clock)
    with pulse.gate():
        nexus = Nexus(root / "nexus.db", "lab", clock=clock)
        nexus.register("maker", ["draft"], verified=True)
        nexus.register("reader", ["review"], verified=True)
        nexus.plan([dict(id="quote", capability="draft", criteria="Check price")])
        nexus.finish(nexus.claim("quote", "maker"), {"price_cents": 2400})
        stat = nexus.path.stat()
        generation = f"local-{stat.st_dev}-{stat.st_ino}"
        host = NexusTarget(pulse, nexus, source="quotes", epoch=generation,
                           reviewer="reader", exclusive=True, permitted=lambda: True)
        event = host.submission("quote")
        key = pulse.ingest(event)
    now += 900
    with pulse.gate():
        pulse.tick({key: host.view(event)})
    if key in pulse.pending() and host.dispatch(key)["state"] == "acknowledged":
        ticket = host.claim(key)
        print(host.run(key, ticket, review)["state"])
        with pulse.gate():
            print("source", nexus.status("quote")["state"])
            print("review", nexus.status(ticket["task"])["state"])


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        main(Path(directory))
