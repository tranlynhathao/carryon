"""What an agent's turn costs on real projects: 30 commits of one, replayed as 30 turns, with a
build after each where the project has one, saved by carryon, restic and tar | zstd over 200 Mbit/s.
Then the last turn is restored into an empty folder. Linux with sudo and Docker, as bench.py.

    uv run python bench/projects.py ripgrep --out ripgrep.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from bench import HOST, KEYS, S3, Bench, census, inside, machine, network, same, sh, shape, wait_for

TURNS = 30
LINK = "200mbit"
BUCKETS = {"carryon": "carryon", "restic": f"restic-{LINK}", "tar+zstd": "tar"}
# name: (repository, tag, once before the first turn, after every turn)
PROJECTS: dict[str, tuple[str, str, str, str]] = {
    "flask": (
        "pallets/flask",
        "3.1.0",
        "python3 -m venv .venv && .venv/bin/pip install -q -e . pytest",
        ".venv/bin/python -m compileall -q src tests",
    ),
    "django": ("django/django", "5.1.4", "", "python3 -m compileall -q django"),
    "express": ("expressjs/express", "v5.0.1", "", "npm install --ignore-scripts --no-audit"),
    "axios": ("axios/axios", "v1.7.9", "", "npm install --ignore-scripts --no-audit"),
    "ripgrep": ("BurntSushi/ripgrep", "14.1.1", "", "cargo build -q"),
    "gin": ("gin-gonic/gin", "v1.10.0", "", "go build ./... && go test -run NONE ./..."),
    "fmt": (
        "fmtlib/fmt",
        "11.1.1",
        "cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug",
        "cmake --build build -j4",
    ),
    "redis": ("redis/redis", "7.4.1", "", "make -j4"),
}


def build(ws: Path, command: str) -> bool:
    # What Go fetches and compiles stays in the workspace, writable so that it can be removed.
    env = os.environ | {
        "GOCACHE": str(ws / ".cache" / "go"),
        "GOMODCACHE": str(ws / ".cache" / "mod"),
        "GOFLAGS": "-modcacherw",
    }
    done = subprocess.run(command, shell=True, cwd=ws, env=env, capture_output=True, text=True)
    if done.returncode:
        print(f"{command} failed: {done.stderr[-2000:]}", file=sys.stderr, flush=True)
    return done.returncode == 0


def database_bytes() -> int:
    asked = "SELECT pg_database_size('carryon')"
    psql = ["psql", "-U", "carryon", "-d", "carryon", "-Atc", asked]
    return int(sh("docker", "compose", "exec", "-T", "postgres", *psql))


def replay(bench: Bench, name: str) -> dict[str, object]:
    repository, tag, once, each = PROJECTS[name]
    ws = bench.ws
    url = f"https://github.com/{repository}"
    sh("git", "clone", "-q", "--depth", "200", "--branch", tag, url, str(ws))
    commits = sh("git", "-C", str(ws), "rev-list", "--first-parent", "-n", str(TURNS + 1), "HEAD")
    turns = commits.split()[::-1]
    if len(turns) != TURNS + 1:
        sys.exit(f"{name}: only {len(turns)} commits")
    sh("git", "-C", str(ws), "checkout", "-q", "-f", turns[0])
    failed_builds = 0 if not once or build(ws, once) else 1
    empty = database_bytes()
    for turn, commit in enumerate(turns):
        sh("git", "-C", str(ws), "checkout", "-q", "-f", commit)
        failed_builds += not build(ws, each)
        files, size = census(ws)
        for tool in BUCKETS:
            about = {"tool": tool, "turn": turn, "files": files, "bytes": size}
            bench.measure(bench.save(tool, LINK, turn), op="save", link=LINK, **about)
    stored = {tool: bench.stored(bucket) for tool, bucket in BUCKETS.items()}
    stored["carryon"] += database_bytes() - empty  # what the service keeps beside the objects
    for tool in BUCKETS:
        into = bench.root / f"new-{tool}"
        command = bench.restore(tool, LINK, TURNS, into)
        bench.measure(command, op="restore", tool=tool, turn=TURNS, link=LINK)
        same(ws, into)
        shutil.rmtree(into)
    return {"project": name, "tag": tag, "stored": stored, "failed_builds": failed_builds}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", choices=list(PROJECTS))
    parser.add_argument("--root", type=Path, default=Path("/tmp/projects"))
    parser.add_argument("--out", type=Path, default=Path("project.json"))
    args = parser.parse_args()

    args.root.mkdir(parents=True, exist_ok=True)
    os.environ |= {
        "CARRYON_KEY": "bench",
        "CARRYON_SERVER": f"http://{HOST}:58090",
        "CARRYON_WORKSPACE": "work",
        "RESTIC_PASSWORD": "bench",
        "RESTIC_REPOSITORY": f"s3:{S3}/{BUCKETS['restic']}",
        "RESTIC_CACHE_DIR": str(args.root / "restic-cache"),
        "AWS_ACCESS_KEY_ID": KEYS[0],
        "AWS_SECRET_ACCESS_KEY": KEYS[1],
    }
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
    bench = Bench(args.root, smoke=False)
    with (args.root / "server.log").open("w") as log:
        command = ["carryon", "serve", "--host", HOST, "--port", "58090"]
        server = subprocess.Popen(command, env=service, stdout=log, stderr=log)
        try:
            wait_for(f"http://{HOST}:58090/healthz")
            shape(LINK)
            for bucket in BUCKETS.values():
                if bucket not in [b["Name"] for b in bench.s3.list_buckets()["Buckets"]]:
                    bench.s3.create_bucket(Bucket=bucket)
            sh(*inside("restic", "init", "-q"))
            found = replay(bench, args.project)
        finally:
            server.terminate()
            server.wait()
    args.out.write_text(json.dumps({"machine": machine(), **found, "rows": bench.rows}, indent=1))


if __name__ == "__main__":
    main()
