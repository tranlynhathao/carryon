"""First saves over the limited link: what the link carried each tenth of a second, and why not."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import bench as b

STEP = 0.1


def sampled(command: list[str]) -> tuple[float, list[float], str]:
    """Run it and note the bytes that left the client's interface, each STEP, as Mbit/s."""
    rx = Path("/sys/class/net/bench0/statistics/rx_bytes")
    stop = threading.Event()
    seen: list[tuple[float, int]] = []

    def watch() -> None:
        while not stop.is_set():
            seen.append((time.time(), int(rx.read_text())))
            stop.wait(STEP)

    os.sync()
    thread = threading.Thread(target=watch)
    thread.start()
    done = subprocess.run(b.inside(*command), capture_output=True, text=True, check=True)
    stop.set()
    thread.join()
    rates = [(n - m) * 8 / (t - s) / 1e6 for (s, m), (t, n) in zip(seen, seen[1:])]
    return seen[0][0], rates, done.stdout


def show(name: str, start: float, rates: list[float]) -> None:
    took = len(rates) * STEP
    print(f"== {name}: {took:.1f} s; link used in each second, % of 200 Mbit/s:")
    per = int(1 / STEP)
    print("   " + " ".join(f"{sum(rates[i:i + per]) / per / 2:.0f}" for i in range(0, len(rates), per)))
    idle = sum(max(0.0, 1 - r / 191) for r in rates) * STEP
    first = next(i for i, r in enumerate(rates) if r > 100) * STEP
    print(f"   carried nothing for {idle:.1f} s in all; first second above half rate at {first:.1f} s")


def main() -> None:
    root = Path("/tmp/bench")
    root.mkdir(exist_ok=True)
    os.environ |= {
        "CARRYON_SERVER": f"http://{b.HOST}:58090",
        "CARRYON_KEY": "x",
        "RESTIC_PASSWORD": "x",
        "AWS_ACCESS_KEY_ID": b.KEYS[0],
        "AWS_SECRET_ACCESS_KEY": b.KEYS[1],
        "RESTIC_CACHE_DIR": str(root / "restic-cache"),
    }
    b.KEPT = b.KEPT + ",CARRYON_TRACE,SENDERS"
    b.network()
    b.sh("docker", "compose", "-f", "compose.yaml", "-f", "bench/compose.yaml", "up", "-d", "--wait")
    service = os.environ | {
        "DATABASE_URL": "postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon",
        "S3_ENDPOINT": "http://127.0.0.1:58334",
        "S3_PUBLIC_ENDPOINT": b.S3,
        "S3_ACCESS_KEY": b.KEYS[0],
        "S3_SECRET_KEY": b.KEYS[1],
    }
    one = b.Bench(root, False)
    one.make()
    b.shape("200mbit")
    for turn in range(2):
        repository = f"s3:{b.S3}/restic-trace-{turn}"
        os.environ["RESTIC_REPOSITORY"] = repository
        b.sh(*b.inside("restic", "init", "-q"))
        subprocess.run(["rm", "-rf", str(one.ws / ".carryon")], check=True)
        start, rates, _ = sampled(["restic", "backup", "-q", str(one.ws)])
        show("restic", start, rates)

        key = f"trace-{turn}-{time.time_ns()}"
        log = (root / "server.log").open("w")
        server = subprocess.Popen(
            ["carryon", "serve", "--host", b.HOST, "--port", "58090"],
            env=service | {"CARRYON_BOOTSTRAP_KEY": key},
            stderr=log,
        )
        b.wait_for(f"http://{b.HOST}:58090/healthz")
        os.environ["CARRYON_KEY"] = key
        trace = root / f"trace-{turn}"
        os.environ["CARRYON_TRACE"] = str(trace)
        start, rates, out = sampled(["carryon", "save", str(one.ws), "--json"])
        show("carryon", start, rates)
        print("  ", out.strip())
        requests = [line.split() for line in trace.read_text().splitlines()]
        firsts = {}
        for began, took, method, path, size, status in requests:
            kind = f"{method} {path if path.startswith('v1') else 'store'}"
            at = float(began) - start
            firsts.setdefault(kind, []).append((at, float(took), int(size)))
        for kind, seen in sorted(firsts.items()):
            seen.sort()
            print(
                f"   {kind:28} n {len(seen):4} first at {seen[0][0]:6.2f} last ends"
                f" {max(a + t for a, t, _ in seen):6.2f} median {sorted(t for _, t, _ in seen)[len(seen) // 2]:.3f}"
                f" sizes up to {max(s for _, _, s in seen)}"
            )
        server.terminate()
        server.wait()
        print("  ", *[l.strip() for l in (root / "server.log").read_text().splitlines() if "COMMIT" in l])


if __name__ == "__main__":
    main()
