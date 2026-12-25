"""First saves in the conditions of the benchmark, with the time of every request."""

import collections
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import bench as b


def main() -> None:
    root = Path("/tmp/bench")
    root.mkdir(exist_ok=True)
    os.environ |= {"CARRYON_SERVER": f"http://{b.HOST}:58090", "CARRYON_KEY": "x", "RESTIC_PASSWORD": "x"}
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
    for turn, senders in enumerate((2, 4, 1, 2, 4, 8)):
        key = f"trace-{turn}"
        server = subprocess.Popen(
            ["carryon", "serve", "--host", b.HOST, "--port", "58090"],
            env=service | {"CARRYON_BOOTSTRAP_KEY": key},
        )
        b.wait_for(f"http://{b.HOST}:58090/healthz")
        os.environ["CARRYON_KEY"] = key
        trace = root / f"trace-{turn}"
        os.environ |= {"CARRYON_TRACE": str(trace), "SENDERS": str(senders)}
        subprocess.run(["rm", "-rf", str(one.ws / ".carryon")], check=True)
        os.sync()
        code = (
            "import os; from carryon import cli, save;"
            "save.save.__wrapped__.__kwdefaults__['workers'] = int(os.environ['SENDERS']); cli.main()"
        )
        start = time.perf_counter()
        done = b.sh(*b.inside(sys.executable, "-c", code, "save", str(one.ws), "--json"))
        print(f"== senders {senders}: {time.perf_counter() - start:.2f} s {done.strip()}", flush=True)
        requests = [line.split() for line in trace.read_text().splitlines()]
        kinds = collections.defaultdict(list)
        for began, took, method, path, size, status in requests:
            kind = f"{method} {path if path.startswith('v1') else 'store'} {status}"
            kinds[kind].append(float(took))
        for kind, times in sorted(kinds.items()):
            times.sort()
            print(f"   {kind:32} n {len(times):4} sum {sum(times):7.2f} median {times[len(times) // 2]:.3f} max {times[-1]:.3f}")
        # When the link carried nothing: the time no upload was under way.
        busy, end = 0.0, 0.0
        puts = sorted((float(r[0]), float(r[0]) + float(r[1]), int(r[4])) for r in requests if r[2] == "PUT")
        for began, done_at, _ in puts:
            busy += max(0.0, done_at - max(began, end))
            end = max(end, done_at)
        total = sum(size for _, _, size in puts)
        print(f"   uploads under way {busy:.1f} s of {end - puts[0][0]:.1f} s, {total * 8 / busy / 1e6:.0f} Mbit/s while under way")
        server.terminate()
        server.wait()


if __name__ == "__main__":
    main()
