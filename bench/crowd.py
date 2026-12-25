"""200 clients of 20 tenants save at the same moment, save again after a change, and restore. Every
restored folder is compared with the one its client saved. Linux or macOS with Docker.

    docker compose up -d --wait && uv run python bench/crowd.py --out crowd.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import platform
import queue
import random
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from multiprocessing.synchronize import Barrier
from pathlib import Path
from typing import Any

import httpx
from psycopg_pool import ConnectionPool

from carryon import HttpRemote
from carryon.catalog import Catalog
from carryon.restore import restore
from carryon.save import save

ADDRESS = "http://127.0.0.1:58091"
DATABASE = "postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon"
SERVICE = {
    "DATABASE_URL": DATABASE,
    "S3_ENDPOINT": "http://127.0.0.1:58334",
    "S3_ACCESS_KEY": "carryon-dev",
    "S3_SECRET_KEY": "carryon-dev-secret",
}


def write(folder: Path, seed: str, count: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    choose = random.Random(seed)
    for i in range(count):
        lines = (f"{choose.randrange(10**12)}\n" for _ in range(choose.randrange(20, 1500)))
        (folder / f"f{i:03d}.txt").write_text("".join(lines))


def digest(folder: Path) -> str:
    whole = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file() and ".carryon" not in path.parts:
            content = hashlib.sha256(path.read_bytes()).digest()
            whole.update(bytes(path.relative_to(folder)) + b"\0" + content)
    return whole.hexdigest()


def client(number: int, tenant: int, key: str, root: Path, start: Barrier, out: Any) -> None:
    told_to_wait = 0
    send = httpx.Client.send

    def counted(self: httpx.Client, request: httpx.Request, **more: Any) -> httpx.Response:
        nonlocal told_to_wait
        reply = send(self, request, **more)
        told_to_wait += reply.status_code == 429
        return reply

    httpx.Client.send = counted  # type: ignore[method-assign]
    said: dict[str, object] = {"client": number}
    try:
        work = root / f"c{number}" / "work"
        write(work / "shared", f"tenant {tenant}", 60)  # the same for all clients of a tenant
        write(work / "own", f"client {number}", 60)
        remote = HttpRemote(ADDRESS, key, f"client-{number}")
        for turn in ("first", "second"):
            start.wait(600)
            began = time.perf_counter()
            saved = save(work, remote, note=turn)
            said[turn] = time.perf_counter() - began
            write(work / "own" / "more", f"client {number}, turn two", 5)
        back = root / f"c{number}" / "back"
        start.wait(600)
        began = time.perf_counter()
        restore(back, remote, saved.snapshot)
        said["restore"] = time.perf_counter() - began
        history = remote.snapshots()
        if digest(back) != digest(work):
            raise AssertionError("the restored folder is not the one this client saved")
        if [s.note for s in history] != ["second", "first"]:
            raise AssertionError(f"the workspace has the snapshots {[s.note for s in history]}")
        remote.close()
    except Exception:
        said["error"] = traceback.format_exc()
        start.abort()
    said["told_to_wait"] = told_to_wait
    out.put(said)


def round_of(clients: int, tenants: int, rate: float, root: Path) -> dict[str, object]:
    env = os.environ | SERVICE | {"CARRYON_RATE": str(rate), "CARRYON_BOOTSTRAP_KEY": "crowd"}
    log = (root / f"service-{rate:g}.log").open("w")
    server = subprocess.Popen(
        [sys.executable, "-m", "carryon.cli", "serve", "--port", ADDRESS.rsplit(":", 1)[1]],
        env=env,
        stdout=log,
        stderr=log,
    )
    try:
        for _ in range(100):
            try:
                httpx.get(f"{ADDRESS}/healthz")
                break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            sys.exit(f"the service did not come up; see {log.name}")
        keys = [uuid.uuid4().hex for _ in range(tenants)]  # new tenants: nothing is stored yet
        with ConnectionPool(DATABASE, min_size=1) as pool:
            for key in keys:
                Catalog(pool).add_tenant(key)
        # Fork on Linux, so that 200 clients share the memory of their imports.
        fork = multiprocessing.get_context("fork" if sys.platform == "linux" else "spawn")
        start, out = fork.Barrier(clients), fork.Queue()
        folder = root / f"rate-{rate:g}"
        processes = [
            fork.Process(
                target=client,
                args=(n, n % tenants, keys[n % tenants], folder, start, out),
                daemon=True,
            )
            for n in range(clients)
        ]
        began = time.perf_counter()
        for process in processes:
            process.start()
        said: list[dict[str, Any]] = []
        while len(said) < clients:
            try:
                said.append(out.get(timeout=10))
            except queue.Empty:
                if not any(p.is_alive() for p in processes) and out.empty():
                    break  # some died without a word
        for _ in range(clients - len(said)):
            said.append({"error": "the client's process died", "told_to_wait": 0})
        took = time.perf_counter() - began
        for process in processes:
            process.join(60)
    finally:
        server.terminate()
        server.wait()
    errors = [s["error"] for s in said if "error" in s]
    found: dict[str, object] = {
        "clients": clients,
        "tenants": tenants,
        "requests_a_second_per_tenant": rate,
        "failed": len(errors),
        "errors": errors[:5],
        "times_told_to_wait": sum(s["told_to_wait"] for s in said),
        "seconds_in_all": round(took, 1),
    }
    for what in ("first", "second", "restore"):
        times = sorted(float(s[what]) for s in said if what in s)
        if times:
            found[what] = {
                "median": round(statistics.median(times), 2),
                "95th": round(times[int(0.95 * (len(times) - 1))], 2),
                "slowest": round(times[-1], 2),
            }
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, default=200)
    parser.add_argument("--tenants", type=int, default=20)
    parser.add_argument("--rates", type=float, nargs="+", default=[0, 5])
    parser.add_argument("--out", type=Path, default=Path("crowd.json"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        rounds = [round_of(args.clients, args.tenants, rate, Path(scratch)) for rate in args.rates]
    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
    found = {
        "machine": {"system": platform.platform(), "processors": os.cpu_count()},
        "commit": commit.stdout.strip(),
        "rounds": rounds,
    }
    args.out.write_text(json.dumps(found, indent=1))
    print(json.dumps(found, indent=1))
    if any(r["failed"] for r in rounds):
        sys.exit("some clients failed")


if __name__ == "__main__":
    main()
