"""Many clients at once, and what each tenant may store. Against the real services."""

import os
import random
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import httpx
import msgspec
import pytest
from starlette.applications import Starlette

from carryon.client import QuotaExceededError
from carryon.restore import restore
from carryon.save import save
from carryon.server import collect_garbage
from carryon.wire import Upload

from .conftest import Connect
from .test_roundtrip import picture

CLIENTS = 20


def tenant(app: Starlette, quota: int | None = None) -> tuple[str, int]:
    key = uuid.uuid4().hex
    app.state.catalog.add_tenant(key)
    number = app.state.catalog.tenant(key)
    app.state.catalog.set_quota(number, quota)
    return key, number


def fill(folder: Path, seed: int, shared: bytes) -> None:
    """Contents that all clients have, contents of its own, and many small files."""
    mine = random.Random(seed)
    folder.mkdir(exist_ok=True)
    (folder / "shared.bin").write_bytes(shared)
    (folder / "own.bin").write_bytes(mine.randbytes(2 << 20))
    for n in range(50):
        (folder / f"f{n}").write_text(f"{n} of {seed} " * mine.randrange(1, 50))


def test_twenty_clients_save_at_once(
    app: Starlette, url: str, connect: Connect, tmp_path: Path
) -> None:
    key, number = tenant(app)
    shared = random.Random(0).randbytes(3 << 20)
    folders = [tmp_path / f"agent-{n}" for n in range(CLIENTS)]
    # Every other client saves into the same workspace, the rest into their own.
    names = ["team" if n % 2 else f"agent-{n}" for n in range(CLIENTS)]

    cli = [sys.executable, "-c", "from carryon.cli import main; main()"]

    def command(n: int) -> str:
        done = subprocess.run(
            [*cli, "save", str(folders[n]), "--workspace", names[n]],
            env=os.environ | {"CARRYON_KEY": key, "CARRYON_SERVER": url},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    stop = threading.Event()

    def collect() -> None:
        while not stop.is_set():  # collection runs under the saves all along
            collect_garbage(app.state.catalog, app.state.store, timedelta(seconds=60))
            stop.wait(0.05)

    for n, folder in enumerate(folders):
        fill(folder, n, shared)
    collector = threading.Thread(target=collect)
    collector.start()
    try:
        with ThreadPoolExecutor(CLIENTS) as pool:
            first = list(pool.map(command, range(CLIENTS)))
            pictures = [picture(folder) for folder in folders]
            # Forget the first round and make its packs look old: what the second round reuses
            # is now open to collection unless the save that asks about it holds on to it.
            for snapshot in first:
                connect(key=key).delete(snapshot)
            with app.state.catalog.pool.connection() as db:
                db.execute(
                    "UPDATE packs SET created_at = now() - interval '1 hour' WHERE tenant = %s",
                    (number,),
                )
            for n, folder in enumerate(folders):
                (folder / "turn").write_text(f"second turn of {n}")
            second = list(pool.map(command, range(CLIENTS)))
    finally:
        stop.set()
        collector.join()
    assert len(set(second)) == CLIENTS
    for n, snapshot in enumerate(second):
        back = tmp_path / f"back-{n}"
        restore(back, connect(key=key), snapshot)
        expected = pictures[n] | {b"turn": picture(folders[n])[b"turn"]}
        assert picture(back) == expected, f"client {n} got something else back"


def test_a_tenant_cannot_store_more_than_its_quota(
    app: Starlette, connect: Connect, tmp_path: Path
) -> None:
    key, number = tenant(app, quota=3 << 20)
    other, _ = tenant(app, quota=64 << 20)
    large, small = tmp_path / "large", tmp_path / "small"
    for folder, size in ((large, 8 << 20), (small, 1 << 20)):
        folder.mkdir()
        (folder / "data").write_bytes(random.Random(size).randbytes(size))
    with pytest.raises(QuotaExceededError, match="quota exceeded"):
        save(large, connect(key=key))
    assert app.state.catalog.usage(number)[0] <= 3 << 20
    assert connect(key=key).snapshots() == []
    save(large, connect(key=other))  # one tenant's limit is nobody else's
    # What the failed save left behind is freed by collection.
    collect_garbage(app.state.catalog, app.state.store, timedelta(0))
    snapshot = save(small, connect(key=key)).snapshot
    restore(tmp_path / "back", connect(key=key), snapshot)
    assert picture(tmp_path / "back") == picture(small)


def test_clients_racing_for_the_last_room_do_not_exceed_it(
    app: Starlette, connect: Connect, tmp_path: Path
) -> None:
    quota = 5 << 20
    key, number = tenant(app, quota=quota)
    for n in range(CLIENTS):
        (tmp_path / str(n)).mkdir()
        (tmp_path / str(n) / "data").write_bytes(random.Random(n).randbytes(1 << 20))

    def attempt(n: int) -> str:
        try:
            return save(tmp_path / str(n), connect(key=key, workspace=str(n))).snapshot
        except QuotaExceededError:
            return ""

    with ThreadPoolExecutor(CLIENTS) as pool:
        saved = list(pool.map(attempt, range(CLIENTS)))
    assert app.state.catalog.usage(number)[0] <= quota
    assert 0 < sum(bool(s) for s in saved) < CLIENTS
    for n, snapshot in enumerate(saved):
        if snapshot:
            restore(tmp_path / f"back-{n}", connect(key=key), snapshot)
            assert picture(tmp_path / f"back-{n}") == picture(tmp_path / str(n))


def test_an_upload_takes_only_the_size_it_was_asked_for(connect: Connect) -> None:
    remote = connect()
    upload = remote._ask("POST", "/v1/uploads", list[Upload], msgspec.msgpack.encode([10]))[0]
    assert httpx.put(upload.url, content=bytes(1000)).status_code >= 400
    assert httpx.put(upload.url, content=bytes(10)).status_code == 200
