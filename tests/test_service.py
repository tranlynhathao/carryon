import dataclasses
import os
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import msgspec
import psycopg
import pytest
from psycopg import sql
from psycopg_pool import ConnectionPool
from starlette.applications import Starlette

from carryon import client as clients
from carryon import packs
from carryon.catalog import STORED, Catalog
from carryon.chunks import digest
from carryon.client import HttpRemote, RateLimitedError, ServiceError
from carryon.packs import CorruptError
from carryon.remote import MissingChunksError, Pack
from carryon.restore import restore
from carryon.save import save
from carryon.server import collect_garbage, create_app
from carryon.tree import Entry, Manifest
from carryon.wire import NewPack, Upload

from .conftest import SETTINGS, Connect, serving
from .test_roundtrip import picture, root  # noqa: F401

NOW = timedelta(0)


def tree(*chunks: bytes) -> bytes:
    files = (Entry(b"%d" % i, "file", 0o644, 0, len(c), (digest(c),)) for i, c in enumerate(chunks))
    return Manifest(tuple(files)).encode()


def pack(*chunks: bytes) -> Pack:
    return packs.build((digest(c), c) for c in chunks)


def test_a_key_is_needed(connect: Connect) -> None:
    with pytest.raises(ServiceError, match="unknown API key"):
        connect(key="wrong").missing([])


def test_tenants_cannot_see_each_other(app: Starlette, connect: Connect) -> None:
    other = uuid.uuid4().hex
    app.state.catalog.add_tenant(other)
    mine, theirs = connect(), connect(key=other)
    mine.upload(pack(b"secret"))
    snapshot = mine.commit(tree(b"secret"))
    assert mine.missing([digest(b"secret")]) == set()
    assert theirs.missing([digest(b"secret")]) == {digest(b"secret")}
    assert theirs.snapshots() == []
    with pytest.raises(MissingChunksError):
        theirs.commit(tree(b"secret"))
    with pytest.raises(MissingChunksError):
        theirs.locate([digest(b"secret")])
    for refused in (theirs.manifest, theirs.delete):
        with pytest.raises(ServiceError, match="no such snapshot"):
            refused(snapshot)


def test_a_snapshot_needs_all_its_chunks(connect: Connect) -> None:
    remote = connect()
    remote.upload(pack(b"one"))
    with pytest.raises(MissingChunksError) as refused:
        remote.commit(tree(b"one", b"two"))
    assert refused.value.chunks == {digest(b"two")}
    assert remote.snapshots() == []


def test_saving_the_same_tree_twice_gives_one_snapshot(connect: Connect) -> None:
    remote = connect()
    remote.upload(pack(b"one"))
    assert remote.commit(tree(b"one")) == remote.commit(tree(b"one"))
    assert [(s.files, s.bytes) for s in remote.snapshots()] == [(1, 3)]


def test_an_upload_that_did_not_arrive_is_refused(connect: Connect) -> None:
    remote, body = connect(), pack(b"one")
    sizes = msgspec.msgpack.encode([len(body.body)])
    upload = remote._ask("POST", "/v1/uploads", list[Upload], sizes)[0]
    new = msgspec.msgpack.encode(NewPack(body.id, upload.object, len(body.body), body.places))
    with pytest.raises(ServiceError, match="not complete"):
        clients._send(remote._api, "POST", "/v1/packs", new)


def test_garbage_is_what_no_snapshot_needs(app: Starlette, connect: Connect) -> None:
    catalog, store, remote = app.state.catalog, app.state.store, connect()
    remote.upload(pack(b"kept"))
    remote.upload(pack(b"dropped"))
    kept, dropped = remote.commit(tree(b"kept")), remote.commit(tree(b"dropped"))
    remote.delete(dropped)
    collect_garbage(catalog, store, timedelta(hours=1))
    assert remote.missing([digest(b"dropped")]) == set()  # too young to be removed
    assert collect_garbage(catalog, store, NOW) >= 2  # the pack and the manifest
    assert remote.missing([digest(b"dropped"), digest(b"kept")]) == {digest(b"dropped")}
    place = remote.locate([digest(b"kept")])[digest(b"kept")]
    frame = remote.fetch(place.pack, place.start, place.length)
    assert dict(packs.unpack(frame, {digest(b"kept"): place})) == {digest(b"kept"): b"kept"}
    assert remote.manifest(kept) == tree(b"kept")
    assert catalog.collect(NOW) == []


def test_a_pack_a_save_relies_on_outlives_garbage_collection(
    app: Starlette, connect: Connect
) -> None:
    catalog, store, remote = app.state.catalog, app.state.store, connect()
    shared = pack(b"shared")
    remote.upload(shared)
    with catalog.pool.connection() as db:
        old = "UPDATE packs SET created_at = now() - interval '2 days' WHERE id = %s"
        db.execute(old, (shared.id,))
    assert remote.missing([digest(b"shared")]) == set()  # the save will not send it again
    collect_garbage(catalog, store, timedelta(hours=1))
    remote.commit(tree(b"shared"))


def test_a_pack_that_comes_back_after_it_was_removed_stays(
    app: Starlette, connect: Connect
) -> None:
    catalog, store, remote = app.state.catalog, app.state.store, connect()
    remote.upload(pack(b"again"))
    doomed = catalog.collect(NOW)  # the catalog forgot it, and its object is about to go
    remote.upload(pack(b"again"))
    remote.commit(tree(b"again"))
    store.remove(doomed)
    place = remote.locate([digest(b"again")])[digest(b"again")]
    assert len(remote.fetch(place.pack, place.start, place.length)) == place.length


def test_an_expired_url_is_renewed(connect: Connect) -> None:
    remote = connect()
    remote.upload(pack(b"one"))
    place = remote.locate([digest(b"one")])[digest(b"one")]
    remote._urls[place.pack] = remote._urls[place.pack].replace("X-Amz-Date=2", "X-Amz-Date=1")
    assert len(remote.fetch(place.pack, place.start, place.length)) == place.length


def test_a_busy_service_is_asked_again(
    root: Path,  # noqa: F811
    tmp_path: Path,
    connect: Connect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, seen = httpx.Client.send, dict[str, int]()

    def flaky(self: httpx.Client, request: httpx.Request, **more: object) -> httpx.Response:
        asked = f"{request.method} {request.url}"
        seen[asked] = count = seen.get(asked, 0) + 1
        if count == 1:
            return httpx.Response(503, request=request)
        reply = real(self, request, **more)  # type: ignore[arg-type]
        if count == 2:  # it was done, but the answer got lost
            reply.close()
            raise httpx.ReadError("dropped")
        return reply

    monkeypatch.setattr(httpx.Client, "send", flaky)
    remote = connect()
    restore(tmp_path / "back", remote, save(root, remote).snapshot)
    assert picture(tmp_path / "back") == picture(root)
    assert len(remote.snapshots()) == 1
    assert max(seen.values()) >= 3  # it did go wrong, twice


@pytest.fixture
def limited() -> Iterator[tuple[Starlette, str]]:
    """A service of its own that lets a tenant ask 5 times a second, and its address."""
    if not os.environ.get("CARRYON_SERVICES"):
        pytest.skip("needs `make services` and CARRYON_SERVICES=1")
    app = create_app(dataclasses.replace(SETTINGS, rate=5, burst=2))
    with serving(app) as address:
        yield app, address


def test_a_client_held_back_waits_and_gets_through(
    root: Path,  # noqa: F811
    tmp_path: Path,
    limited: tuple[Starlette, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, address = limited
    key = uuid.uuid4().hex
    app.state.catalog.add_tenant(key)
    real, answers = httpx.Client.send, list[int]()

    def noted(self: httpx.Client, request: httpx.Request, **more: object) -> httpx.Response:
        reply = real(self, request, **more)  # type: ignore[arg-type]
        if str(request.url).startswith(address):  # the store's requests are not limited
            answers.append(reply.status_code)
        return reply

    monkeypatch.setattr(httpx.Client, "send", noted)
    remote = HttpRemote(address, key, "work")
    started = time.monotonic()
    restore(tmp_path / "back", remote, save(root, remote).snapshot)
    took = time.monotonic() - started
    assert picture(tmp_path / "back") == picture(root)
    assert answers.count(429) > 0
    let_through = sum(status != 429 for status in answers)
    assert took >= (let_through - 2) / 5 - 0.05  # two at once, then five a second

    monkeypatch.setattr("carryon.client.PATIENCE", 0.0)

    def ask_often() -> None:
        for _ in range(10):
            remote.snapshots()

    with pytest.raises(RateLimitedError):
        ask_often()
    remote.close()


@pytest.mark.parametrize("size", [3, 5])
def test_a_reply_of_another_size_than_asked_for_is_refused(size: int) -> None:
    store = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(206, content=bytes(size)))
    )
    with pytest.raises(CorruptError, match="asked for 4 bytes"):
        clients._send(store, "GET", "http://store/pack", into=bytearray(4))


def test_the_sizes_of_a_snapshot_are_checked(connect: Connect) -> None:
    remote = connect()
    remote.upload(pack(b"one"))
    lying = Manifest((Entry(b"a", "file", 0o644, 0, 4000, (digest(b"one"),)),))
    with pytest.raises(ServiceError, match="add up"):
        remote.commit(lying.encode())
    huge = Manifest((Entry(b"a", "file", 0o644, 0, 1 << 50, (digest(b"one"),)),))
    with pytest.raises(ServiceError, match="more than"):
        remote.commit(huge.encode())


def test_a_pack_that_claims_too_much_is_refused(connect: Connect) -> None:
    remote, body = connect(), pack(b"one")
    ((chunk, place),) = body.places.items()
    large = msgspec.structs.replace(place, size=1 << 30)
    with pytest.raises(ServiceError, match="too large"):
        remote.upload(Pack(body.id, body.body, {chunk: large}))


def test_only_what_differs_from_the_parent_travels(connect: Connect) -> None:
    remote = connect()
    remote.upload(pack(b"one", b"two", b"three"))
    base, new = tree(b"one", b"two"), tree(b"one", b"three")
    first = remote.commit(base)
    second = remote.commit(new, first, base=base)
    assert remote.manifest(second) == new
    assert remote.manifest(second, (first, base)) == new
    # A base that is not the parent's, and one the service has forgotten: sent whole instead.
    third = remote.commit(tree(b"two"), second, base=base)
    assert remote.manifest(third) == tree(b"two")
    remote.delete(first)
    assert remote.manifest(third, (first, base)) == tree(b"two")


def test_a_renewed_snapshot_keeps_its_packs_though_it_is_deleted(
    app: Starlette, connect: Connect
) -> None:
    catalog, store, remote = app.state.catalog, app.state.store, connect()
    held = pack(b"held")
    remote.upload(held)
    first = remote.commit(tree(b"held"))
    with catalog.pool.connection() as db:
        old = "UPDATE packs SET created_at = now() - interval '2 days' WHERE id = %s"
        db.execute(old, (held.id,))
    assert remote.renew(first)  # the save that follows will not ask about these chunks
    remote.delete(first)
    collect_garbage(catalog, store, timedelta(hours=1))
    assert not remote.renew(first)  # it is gone, but what it held is still there
    remote.commit(tree(b"held"))


@pytest.mark.parametrize("analyzed", ["empty", "another tenant only"])
def test_chunks_are_found_by_id_while_statistics_are_old(app: Starlette, analyzed: str) -> None:
    name = f"plan_{uuid.uuid4().hex}"
    rows = (
        "INSERT INTO chunks SELECT %(tenant)s, sha256(n::text::bytea), 'p', 0, 1, 0, 1"
        " FROM generate_series(1, 20000) n"
    )
    with psycopg.connect(SETTINGS.database, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            fresh = SETTINGS.database.rsplit("/", 1)[0] + f"/{name}"
            with ConnectionPool(fresh, min_size=1) as pool:
                Catalog(pool).migrate()
                with pool.connection() as db:
                    db.execute("ALTER TABLE chunks SET (autovacuum_enabled = off)")
                    db.execute("INSERT INTO tenants (key_hash) VALUES ('x'), ('y')")
                    db.execute("INSERT INTO packs VALUES (1, 'p', 'o', 1), (2, 'p', 'q', 1)")
                    # The statistics lag behind, as they do during a first save.
                    if analyzed != "empty":
                        db.execute(rows, {"tenant": 1})
                    db.execute("ANALYZE chunks")
                    db.execute(rows, {"tenant": 2})
                    ids = [digest(b"%d" % n) for n in range(700)]
                    plan = db.execute(
                        f"EXPLAIN SELECT c.id FROM {STORED}", {"tenant": 2, "ids": ids}
                    ).fetchall()
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
    text = "\n".join(line for (line,) in plan)
    assert "using chunks_pkey" in text, text
    assert "(id = wanted.id)" in text, text
