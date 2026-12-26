"""What 0.1.0 saved, read by this code: its own service and client, as released, write a database
and a bucket, and then ours are started on them.

CARRYON_V010 names the folder that holds the `carryon` of an install of the released wheel with
the `server` and `crypto` extras.
"""

import contextlib
import os
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import psycopg
import pytest

from .conftest import SETTINGS
from .test_agent import BIN

OLD = Path(os.environ.get("CARRYON_V010", ""))
pytestmark = pytest.mark.skipif(
    not (os.environ.get("CARRYON_V010") and os.environ.get("CARRYON_SERVICES")),
    reason="needs services and an install of 0.1.0 named by CARRYON_V010",
)
SECRET = bytes(range(32)).hex()


def tree(folder: Path) -> dict[str, tuple[int, str, bytes]]:
    """Every path with its mode, its link target and what it holds."""
    found = {}
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        if not name.startswith(".carryon"):
            link = os.readlink(path) if path.is_symlink() else ""
            data = b"" if link or path.is_dir() else path.read_bytes()
            found[name] = (path.lstat().st_mode, link, data)
    return found


def change(work: Path, turn: int) -> None:
    if turn == 1:
        (work / "src").mkdir(parents=True)
        (work / "empty").mkdir()
        for n in range(200):  # enough for a difference between manifests to be worth storing
            (work / "src" / f"{n}.py").write_text(f"x = {n}\n")
        (work / "large").write_bytes(os.urandom(3_000_000))
        (work / "run.sh").write_text("#!/bin/sh\n")
        (work / "run.sh").chmod(0o755)
        (work / "link").symlink_to("src/1.py")
    (work / "src" / f"{turn}.py").write_text(f"changed in turn {turn}\n")
    (work / f"new-{turn}").write_text("new\n")
    if turn == 3:
        (work / "src" / "7.py").unlink()


@pytest.fixture
def service_env() -> Iterator[dict[str, str]]:
    """A database and a bucket of this test's own."""
    name = f"compat_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(SETTINGS.database, autocommit=True) as db:
        db.execute(f"CREATE DATABASE {name}")
    yield {
        "DATABASE_URL": f"{SETTINGS.database.rsplit('/', 1)[0]}/{name}",
        "S3_ENDPOINT": SETTINGS.s3_endpoint,
        "S3_ACCESS_KEY": SETTINGS.s3_access_key,
        "S3_SECRET_KEY": SETTINGS.s3_secret_key,
        "S3_BUCKET": name.replace("_", "-"),
        "CARRYON_BOOTSTRAP_KEY": "compat",
    }
    with psycopg.connect(SETTINGS.database, autocommit=True) as db:
        db.execute(f"DROP DATABASE {name} WITH (FORCE)")


@contextlib.contextmanager
def serving(install: Path, env: dict[str, str]) -> Iterator[str]:
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    command = [str(install / "carryon"), "serve", "--port", str(port)]
    with subprocess.Popen(command, env=os.environ | env) as process:
        url = f"http://127.0.0.1:{port}"
        for _ in range(600):
            with contextlib.suppress(httpx.TransportError):
                if httpx.get(f"{url}/healthz").is_success:
                    break
            assert process.poll() is None, "the service did not start"
            time.sleep(0.1)
        try:
            yield url
        finally:
            process.terminate()


def test_what_0_1_0_saved_is_read(tmp_path: Path, service_env: dict[str, str]) -> None:
    states: dict[tuple[str, int], dict[str, tuple[int, str, bytes]]] = {}
    service = [""]  # where the one that is running answers

    def carryon(install: Path, kind: str, *arguments: str) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CARRYON_")} | {
            "CARRYON_KEY": "compat",
            "CARRYON_SERVER": service[0],
            "CARRYON_WORKSPACE": kind,
            "XDG_STATE_HOME": str(tmp_path / "state"),
        }
        if kind == "sealed":
            env["CARRYON_SECRET"] = SECRET
        done = subprocess.run(
            [install / "carryon", *arguments], env=env, capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, f"carryon {arguments}: {done.stderr}"

    def holds(install: Path, kind: str, ref: str, turn: int) -> None:
        into = tmp_path / uuid.uuid4().hex[:8]
        carryon(install, kind, "restore", ref, str(into))
        assert tree(into) == states[kind, turn], f"{kind} {ref}"

    def turn_of(install: Path, kind: str, turn: int) -> None:
        change(tmp_path / kind, turn)
        carryon(install, kind, "save", str(tmp_path / kind), "--note", f"turn {turn}")
        states[kind, turn] = tree(tmp_path / kind)

    kinds = ("plain", "sealed")
    with serving(OLD, service_env) as service[0]:
        for kind in kinds:
            for turn in (1, 2, 3):
                turn_of(OLD, kind, turn)

    with serving(BIN, service_env) as service[0]:
        for kind in kinds:
            for turn in (1, 2, 3):
                holds(BIN, kind, f"@{turn}", turn)
            turn_of(BIN, kind, 4)  # on top, with what the folder noted under 0.1.0
            holds(BIN, kind, "@-1", 4)
            carryon(BIN, kind, "prune", "--keep-last", "2")
            holds(BIN, kind, "@1", 3)
            holds(BIN, kind, "@2", 4)
        holds(OLD, "plain", "@-1", 4)  # a client not yet upgraded reads what the new one saved
    checked = subprocess.run(
        [BIN / "carryon", "check", "--data"],
        env=os.environ | service_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
