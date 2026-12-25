"""How long from asking for a snapshot until an agent has run its first commands in it: once with
the whole of it restored into an empty folder, once with it mounted. Linux with sudo, Docker and
FUSE; the client runs in a network namespace as in bench.py, and writes to a JSON file.

    uv run python bench/mounted.py --out mounted.json
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from bench import HOST, KEYS, LINKS, S3, Bench, inside, machine, network, sh, shape, wait_for

# git compares the time and size of each file, not its inode and change time, which no restored or
# mounted file keeps: without this it would read every file again, in either kind of folder.
GIT = ["git", "-c", "core.checkStat=minimal", "-c", "core.trustctime=false"]
TEST = [sys.executable, "tools/testing/kunit/kunit_tool_test.py"]  # a test the kernel has
SMALL_TEST = ["cat", "d0/f0.c"]
MOST_SECONDS = 420  # a step that takes longer is taken to hang


def received() -> int:
    return int(Path("/sys/class/net/bench1/statistics/rx_bytes").read_text())


def use(root: Path, snapshot: str, how: str, smoke: bool) -> None:
    """Inside the client's namespace: bring the snapshot into a folder that is not there yet and
    run two commands in it. A mount is seen only by processes of the same namespace."""
    folder, cache, log = root / "used", root / "cache", root / "mount.log"
    about = ["--workspace", "work"]
    os.sync()
    before, start = received(), time.perf_counter()
    found: dict[str, object] = {"how": how}

    def reached(name: str) -> None:
        found[f"{name}_seconds"] = round(time.perf_counter() - start, 2)
        found[f"{name}_received"] = received() - before
        print(f"{how}: {name} after {found[f'{name}_seconds']} s", file=sys.stderr, flush=True)

    mounted: subprocess.Popen[bytes] | None = None

    def stuck(what: str) -> None:
        if mounted:  # says where each of its threads is, and ends what waits for it
            mounted.send_signal(signal.SIGABRT)
            time.sleep(5)
            print(log.read_text()[-20_000:], file=sys.stderr)
        sys.exit(f"{how}: {what} took more than {MOST_SECONDS} s")

    def run(*command: str) -> str:
        try:
            done = subprocess.run(
                command, cwd=folder, capture_output=True, text=True, timeout=MOST_SECONDS
            )
        except subprocess.TimeoutExpired:
            stuck(command[-1])
        if done.returncode:
            sys.exit(f"{command} failed: {done.stderr[-4000:]}")
        return done.stdout

    if how == "restore":
        sh("carryon", "restore", snapshot, str(folder), *about, timeout=MOST_SECONDS)
    else:
        command = ["carryon", "mount", snapshot, str(folder), "--cache", str(cache), *about]
        with log.open("w") as out:
            env = os.environ | {"PYTHONFAULTHANDLER": "1"}
            mounted = subprocess.Popen(command, stderr=out, env=env)
        while " files, " not in log.read_text():
            if mounted.poll() is not None:
                sys.exit(log.read_text())
            if time.perf_counter() - start > MOST_SECONDS:
                stuck("mounting")
            time.sleep(0.02)
    reached("ready")
    try:
        found["git_status"] = run(*GIT, "status", "--porcelain")
        reached("git_status")
        run(*(SMALL_TEST if smoke else TEST))
        reached("test")
    finally:
        if mounted:
            sh("fusermount3", "-u", "-z", str(folder))
            mounted.wait(60)
    print(json.dumps(found))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/tmp/mounted"))
    parser.add_argument("--out", type=Path, default=Path("mounted.json"))
    parser.add_argument("--smoke", action="store_true", help="a small made-up tree")
    parser.add_argument("--use", nargs=2, metavar=("SNAPSHOT", "HOW"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.use:
        return use(args.root, args.use[0], args.use[1], args.smoke)

    args.root.mkdir(parents=True, exist_ok=True)
    os.environ |= {"CARRYON_KEY": "bench", "CARRYON_SERVER": f"http://{HOST}:58090"}
    network()
    sh("docker", "compose", "-f", "compose.yaml", "-f", "bench/compose.yaml", "up", "-d", "--wait")
    service = os.environ | {
        "DATABASE_URL": "postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon",
        "S3_ENDPOINT": "http://127.0.0.1:58334",
        "S3_PUBLIC_ENDPOINT": S3,
        "S3_ACCESS_KEY": KEYS[0],
        "S3_SECRET_KEY": KEYS[1],
        "CARRYON_BOOTSTRAP_KEY": "bench",
    }
    bench = Bench(args.root, args.smoke)
    rows: list[dict[str, object]] = []
    with (args.root / "server.log").open("w") as log:
        command = ["carryon", "serve", "--host", HOST, "--port", "58090"]
        server = subprocess.Popen(command, env=service, stdout=log, stderr=log)
        try:
            wait_for(f"http://{HOST}:58090/healthz")
            bench.make()
            shape("local")
            saving = ["carryon", "save", str(bench.ws), "--workspace", "work", "--json"]
            snapshot = json.loads(sh(*inside(*saving)))["snapshot"]
            for link in LINKS:
                shape(link)
                for how in ("restore", "mount"):
                    one = args.root / f"{link}-{how}"
                    one.mkdir()
                    asked = [sys.executable, __file__, "--root", str(one), "--use", snapshot, how]
                    asked += ["--smoke"] if args.smoke else []
                    # What it says of its progress goes to the log as it comes.
                    done = subprocess.run(inside(*asked), stdout=subprocess.PIPE, text=True)
                    if done.returncode:
                        sys.exit(f"{link}, {how}: failed")
                    said = done.stdout
                    row = {"link": link} | json.loads(said.splitlines()[-1])
                    print(json.dumps(row), flush=True)
                    rows.append(row)
                    sh("rm", "-rf", str(one))  # a runner's disk does not hold them all
        finally:
            server.terminate()
            server.wait()
    args.out.write_text(json.dumps({"machine": machine(), "rows": rows}, indent=1))


if __name__ == "__main__":
    main()
