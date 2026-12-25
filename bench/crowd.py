"""200 clients of 20 tenants save at the same moment, save again after a change, and restore. Every
restored folder is compared with the one its client saved. Linux or macOS with Docker.

    docker compose up -d --wait && uv run python bench/crowd.py --out crowd.json

One service process first; then the three behind nginx that compose.yaml describes, also held to a
request rate, and with one of the three killed while the clients are saving.
"""

from __future__ import annotations

import argparse
import contextlib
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
from collections.abc import Iterator
from multiprocessing.synchronize import Barrier
from pathlib import Path
from typing import Any

import httpx
from psycopg_pool import ConnectionPool

from carryon import HttpRemote
from carryon.catalog import Catalog
from carryon.restore import restore
from carryon.save import save

# Below the ports Linux gives to outgoing connections: one of 200 clients may hold any of those.
ADDRESS = "http://127.0.0.1:18091"
PROXY = "http://127.0.0.1:18090"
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


def client(
    number: int, tenant: int, key: str, address: str, root: Path, start: Barrier, out: Any
) -> None:
    told_to_wait = repeated = 0
    send = httpx.Client.send

    def counted(self: httpx.Client, request: httpx.Request, **more: Any) -> httpx.Response:
        nonlocal told_to_wait, repeated
        try:
            reply = send(self, request, **more)
        except httpx.TransportError:
            repeated += 1
            raise
        told_to_wait += reply.status_code == 429
        repeated += reply.status_code in (500, 502, 503, 504)
        return reply

    httpx.Client.send = counted  # type: ignore[method-assign]
    said: dict[str, object] = {"client": number}
    try:
        work = root / f"c{number}" / "work"
        write(work / "shared", f"tenant {tenant}", 60)  # the same for all clients of a tenant
        write(work / "own", f"client {number}", 60)
        remote = HttpRemote(address, key, f"client-{number}")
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
    said["told_to_wait"], said["repeated"] = told_to_wait, repeated
    out.put(said)


def compose(*command: str, **env: str) -> str:
    done = subprocess.run(
        ["docker", "compose", "--profile", "many", *command],
        env=os.environ | env,
        capture_output=True,
        text=True,
    )
    if done.returncode:
        sys.exit(f"docker compose {command[0]} failed: {done.stderr[-2000:]}")
    return done.stdout


@contextlib.contextmanager
def one_process(rate: float, log: Path) -> Iterator[str]:
    env = os.environ | SERVICE | {"CARRYON_RATE": str(rate), "CARRYON_BOOTSTRAP_KEY": "crowd"}
    with log.open("w") as out:
        server = subprocess.Popen(
            [sys.executable, "-m", "carryon.cli", "serve", "--port", ADDRESS.rsplit(":", 1)[1]],
            env=env,
            stdout=out,
            stderr=out,
        )
        try:
            yield ADDRESS
        finally:
            server.terminate()
            server.wait()


@contextlib.contextmanager
def behind_proxy(rate: float) -> Iterator[str]:
    """The three processes and the proxy of compose.yaml, new ones for each round."""
    port = PROXY.rsplit(":", 1)[1]
    env = {"CARRYON_RATE": str(rate), "CARRYON_BOOTSTRAP_KEY": "crowd", "CARRYON_PORT": port}
    compose("up", "-d", "--build", "--wait", "--force-recreate", "service", "proxy", **env)
    try:
        yield PROXY
    finally:
        compose("rm", "-sf", "proxy", "service", CARRYON_PORT=port)


def stored_packs(pool: ConnectionPool, keys: list[str]) -> int:
    with pool.connection() as db:
        row = db.execute(
            "SELECT count(*) FROM packs JOIN tenants t ON t.id = packs.tenant"
            " WHERE t.key_hash = ANY(%s)",
            ([hashlib.sha256(key.encode()).digest() for key in keys],),
        ).fetchone()
    assert row
    return int(row[0])


def answering(address: str) -> None:
    for _ in range(150):
        with contextlib.suppress(httpx.TransportError):
            if httpx.get(f"{address}/healthz").is_success:
                return
        time.sleep(0.2)
    sys.exit(f"nothing answers at {address}")


def round_of(
    clients: int, tenants: int, rate: float, root: Path, services: int = 1, kill: bool = False
) -> dict[str, object]:
    name = f"{services}-{rate:g}-{int(kill)}"
    running = behind_proxy(rate) if services > 1 else one_process(rate, root / f"{name}.log")
    killed, packs_then = False, 0
    with running as address, ConnectionPool(DATABASE, min_size=1) as pool:
        answering(address)
        keys = [uuid.uuid4().hex for _ in range(tenants)]  # new tenants: nothing is stored yet
        for key in keys:
            Catalog(pool).add_tenant(key)
        # Fork on Linux, so that 200 clients share the memory of their imports.
        fork = multiprocessing.get_context("fork" if sys.platform == "linux" else "spawn")
        start, out = fork.Barrier(clients), fork.Queue()
        folder = root / name
        processes = [
            fork.Process(
                target=client,
                args=(n, n % tenants, keys[n % tenants], address, folder, start, out),
                daemon=True,
            )
            for n in range(clients)
        ]
        began = time.perf_counter()
        for process in processes:
            process.start()
        said: list[dict[str, Any]] = []
        victim = compose("ps", "-q", "service").split()[0] if kill else ""
        while len(said) < clients:
            # Killed in the middle of the first saves: a quarter of the clients have a pack in.
            if kill and not killed and (packs_then := stored_packs(pool, keys)) >= clients // 4:
                subprocess.run(["docker", "kill", victim], check=True, capture_output=True)
                killed = True
            try:
                said.append(out.get(timeout=0.02 if kill and not killed else 10))
            except queue.Empty:
                if not any(p.is_alive() for p in processes) and out.empty():
                    break  # some died without a word
        for _ in range(clients - len(said)):
            said.append({"error": "the client's process died", "told_to_wait": 0, "repeated": 0})
        took = time.perf_counter() - began
        for process in processes:
            process.join(60)
        if kill:
            alive = len(compose("ps", "-q", "--status", "running", "service").split())
    errors = [s["error"] for s in said if "error" in s]
    found: dict[str, object] = {
        "clients": clients,
        "tenants": tenants,
        "service_processes": services,
        "requests_a_second_per_tenant": rate,
        "failed": len(errors),
        "errors": errors[:5],
        "times_told_to_wait": sum(s["told_to_wait"] for s in said),
        "requests_repeated": sum(s["repeated"] for s in said),
        "seconds_in_all": round(took, 1),
    }
    if kill:
        found["killed_one_while_saving"] = killed
        found["packs_stored_when_killed"] = packs_then
        found["processes_left"] = alive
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
    parser.add_argument("--rate", type=float, default=5, help="for the rate-limited round")
    parser.add_argument("--only-one-process", action="store_true", help="skip the proxy rounds")
    parser.add_argument("--out", type=Path, default=Path("crowd.json"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        wanted: list[tuple[float, int, bool]] = [(0, 1, False), (args.rate, 1, False)]
        if not args.only_one_process:
            wanted += [(0, 3, False), (args.rate, 3, False), (0, 3, True)]
        rounds = [
            round_of(args.clients, args.tenants, rate, Path(scratch), services, kill)
            for rate, services, kill in wanted
        ]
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
