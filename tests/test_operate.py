"""Running the service: its log and metrics, its database's versions, checking and backing it up."""

import dataclasses
import logging
import os
import subprocess
import uuid
from collections.abc import Iterator
from importlib import resources
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg_pool import ConnectionPool

from carryon.catalog import Catalog, NewerSchemaError
from carryon.check import check
from carryon.client import HttpRemote
from carryon.restore import restore
from carryon.save import save
from carryon.server import Settings, Store, create_app

from .conftest import SETTINGS, serving
from .test_roundtrip import picture

pytestmark = pytest.mark.skipif(
    not os.environ.get("CARRYON_SERVICES"), reason="needs `make services` and CARRYON_SERVICES=1"
)


def postgres(tool: str, *args: str, given: bytes = b"") -> bytes:
    """Run one of Postgres's own tools where the server runs."""
    command = ["docker", "compose", "exec", "-T", "postgres", tool, "-U", "carryon", *args]
    return subprocess.run(command, input=given, capture_output=True, check=True).stdout


@pytest.fixture
def fresh() -> Iterator[Settings]:
    """A database and a bucket that no other test uses."""
    name = f"carryon_{uuid.uuid4().hex[:12]}"
    postgres("createdb", name)
    database = SETTINGS.database.rsplit("/", 1)[0] + "/" + name
    yield dataclasses.replace(SETTINGS, database=database, bucket=name.replace("_", "-"))
    postgres("dropdb", "--force", name)


def work_in(folder: Path, **files: bytes) -> Path:
    folder.mkdir(exist_ok=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return folder


def test_each_request_is_logged_under_the_id_the_client_is_told(
    fresh: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(dataclasses.replace(fresh, metrics_key="scrape"), bootstrap_key="key")
    with serving(app) as url, caplog.at_level(logging.INFO, "carryon"):
        ask = {"Authorization": "Bearer key", "X-Request-Id": "from-the-proxy-7"}
        listed = httpx.get(f"{url}/v1/workspaces/private-name/snapshots", headers=ask)
        assert listed.headers["x-request-id"] == "from-the-proxy-7"
        refused = httpx.get(f"{url}/v1/workspaces/w/snapshots", headers={"X-Request-Id": "a b"})
        assert refused.status_code == 401
        assert refused.headers["x-request-id"] != "a b"
        lines = [r.getMessage() for r in caplog.records if r.name == "carryon"]
        assert "request=from-the-proxy-7 operation=snapshots status=200 tenant=1" in lines[0]
        assert "status=401 tenant=-" in lines[1]
        assert "private-name" not in caplog.text

        assert httpx.get(f"{url}/metrics").status_code == 401
        text = httpx.get(f"{url}/metrics", headers={"Authorization": "Bearer scrape"}).text
    assert 'carryon_requests_total{operation="snapshots",status="200"} 1' in text
    assert 'carryon_requests_total{operation="snapshots",status="401"} 1' in text
    assert 'carryon_request_seconds_bucket{operation="snapshots",le="+Inf"} 2' in text
    assert "carryon_tenants 1" in text


def test_without_a_key_there_are_no_metrics(fresh: Settings) -> None:
    with serving(create_app(fresh)) as url:
        assert httpx.get(f"{url}/metrics").status_code == 404


def test_a_database_from_before_versions_is_brought_up_to_date(fresh: Settings) -> None:
    baseline = resources.files("carryon").joinpath("migrations/0001_initial.sql").read_text()
    early = baseline.split("-- Where a snapshot came from")[0]  # as the first service made it
    with psycopg.connect(fresh.database, autocommit=True) as db:
        db.execute(early.encode())
        db.execute("INSERT INTO tenants (key_hash) VALUES ('\\x01')")
    with ConnectionPool(fresh.database, min_size=1) as pool:
        catalog = Catalog(pool)
        catalog.migrate()
        catalog.migrate()  # nothing left to do
        with pool.connection() as db:
            applied = db.execute("SELECT version FROM schema_version ORDER BY version").fetchall()
            assert applied == [(1,), (2,), (3,), (4,)]
            db.execute("SELECT parent, note, tree, stored FROM snapshots")
            assert db.execute("SELECT count(*) FROM tenants").fetchone() == (1,)
            db.execute("INSERT INTO schema_version (version) VALUES (99)")
        with pytest.raises(NewerSchemaError, match="version 99"):
            catalog.migrate()


def test_check_finds_what_is_damaged_and_what_is_not_needed(
    fresh: Settings, tmp_path: Path
) -> None:
    app = create_app(fresh, bootstrap_key="key")
    catalog, store = app.state.catalog, app.state.store
    with serving(app) as url:
        remote = HttpRemote(url, "key", "work")
        work = work_in(tmp_path / "work", one=os.urandom(5000), two=b"text " * 1000)
        save(work, remote)
        remote.close()
    whole = check(catalog, store, data=True)
    assert (whole.damaged, whole.snapshots, whole.packs, whole.verified) == ([], 1, 1, 2)
    assert (whole.unneeded, whole.waiting, whole.orphans) == (0, 0, 0)

    store.write("1/packs/left-behind", b"nobody knows this")
    assert check(catalog, store).orphan_bytes == 17

    [(_, _, pack, _)] = catalog.every_pack()
    body = store.read(pack)
    store.write(pack, body[:-1] + bytes([body[-1] ^ 1]))
    assert check(catalog, store).damaged == []  # the size is right: only reading it shows this
    [damaged] = check(catalog, store, data=True).damaged
    assert "does not have the bytes that were uploaded" in damaged
    store.remove([pack])
    [gone] = check(catalog, store).damaged
    assert "its object is gone" in gone

    store.write(pack, body)
    [(_, _, _, _, manifest, _)] = catalog.every_snapshot()
    store.remove([manifest])
    [lost] = check(catalog, store).damaged
    assert "its manifest is gone" in lost


def test_a_backup_of_the_database_and_then_the_store_comes_back(
    fresh: Settings, tmp_path: Path
) -> None:
    """The order is the database first: objects are written before the rows that name them, so
    every row of the dump has its object in a copy of the store taken afterwards."""
    name = fresh.database.rsplit("/", 1)[1]
    app = create_app(fresh, bootstrap_key="key")
    store: Store = app.state.store
    with serving(app) as url:
        remote = HttpRemote(url, "key", "work")
        work = work_in(tmp_path / "work", one=os.urandom(100_000))
        first = save(work, remote).snapshot
        wanted = picture(work)

        dump = postgres("pg_dump", name)
        work_in(work, two=b"saved while the backup ran")
        save(work, remote)
        copied = {name: store.read(name) for name, _ in store.every()}

        app.state.catalog.pool.close()  # the service and everything it kept are lost
        remote.close()
    store.remove(list(copied))
    postgres("dropdb", "--force", name)

    postgres("createdb", name)
    postgres("psql", "-q", "-v", "ON_ERROR_STOP=1", "-d", name, given=dump)
    for object_, data in copied.items():
        store.write(object_, data)

    app = create_app(fresh)
    found = check(app.state.catalog, app.state.store, data=True)
    assert (found.damaged, found.snapshots) == ([], 1)
    assert found.orphans == 2  # the pack and manifest of the save the dump does not know
    with serving(app) as url:
        remote = HttpRemote(url, "key", "work")
        assert [s.id for s in remote.snapshots()] == [first]
        restore(tmp_path / "back", remote, first)
        remote.close()
    assert picture(tmp_path / "back") == wanted
