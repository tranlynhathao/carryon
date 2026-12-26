"""What is stored where, in Postgres."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import resources
from typing import Any

from psycopg import Connection, errors
from psycopg_pool import ConnectionPool

from .packs import CorruptError
from .remote import MissingChunksError, Place
from .tree import Manifest
from .wire import CONVERSATIONS, NewPack, SnapshotInfo


class UnknownObjectError(LookupError):
    """An upload that was not asked for, or is registered already."""


class OverQuotaError(RuntimeError):
    """A tenant has no room for more."""


class LeasedError(RuntimeError):
    """The workspace is another's to write."""


class BaseGoneError(LookupError):
    """The manifest a difference was taken from was removed meanwhile."""


class _NotNowError(Exception):
    """A move that someone else's save or removal has got in the way of."""


class NewerSchemaError(RuntimeError):
    """The database was changed by a later carryon, which this one does not know."""


_USED = (
    "SELECT (SELECT coalesce(sum(size), 0) FROM packs WHERE tenant = %(tenant)s)"
    " + (SELECT coalesce(sum(size), 0) FROM uploads WHERE tenant = %(tenant)s)"
    " + (SELECT coalesce(sum(stored), 0) FROM snapshots WHERE tenant = %(tenant)s)"
    " + (SELECT coalesce(sum(stored), 0) FROM keyframes WHERE tenant = %(tenant)s)"
)


# The chunks of a tenant among some ids, looked up one by one in the primary key. Asked with
# "id = ANY(...)" while the table is filling and its statistics are old, Postgres reads every chunk
# of the tenant instead, on each of the hundred questions of a first save. See also migrations/.
STORED = (
    "unnest(%(ids)s::bytea[]) AS wanted (id) CROSS JOIN LATERAL"
    " (SELECT * FROM chunks"
    "  WHERE chunks.tenant = %(tenant)s AND chunks.id = wanted.id LIMIT 1) AS c"
)


# A snapshot of a large tree names a hundred thousand chunks. Looked up in several ranges at once
# they are checked in under half the time.
LOOKUPS = 4
MANY = 8000


class Catalog:
    def __init__(self, pool: ConnectionPool, *, quota: int = 0) -> None:
        self.pool = pool
        self.quota = quota
        """Bytes a tenant may store unless its own limit says otherwise; 0 for no limit."""
        self.lookups = ThreadPoolExecutor(2 * LOOKUPS)

    def migrate(self) -> None:
        """Apply the files of migrations/ that the database has not seen, in one transaction."""
        folder = resources.files("carryon").joinpath("migrations")
        steps = sorted(
            (int(f.name.split("_")[0]), f) for f in folder.iterdir() if f.name.endswith(".sql")
        )
        with self.pool.connection() as db:
            db.execute("SELECT pg_advisory_xact_lock(7261)")  # servers may start together
            db.execute(
                "CREATE TABLE IF NOT EXISTS schema_version"
                " (version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            row = db.execute("SELECT coalesce(max(version), 0) FROM schema_version").fetchone()
            assert row
            if row[0] > steps[-1][0]:
                raise NewerSchemaError(
                    f"the database is at version {row[0]}, this carryon knows {steps[-1][0]}"
                )
            for version, step in steps:
                if version > row[0]:
                    db.execute(step.read_bytes())
                    db.execute("INSERT INTO schema_version (version) VALUES (%s)", (version,))

    def add_tenant(self, key: str) -> None:
        with self.pool.connection() as db:
            db.execute(
                "INSERT INTO tenants (key_hash) VALUES (%s) ON CONFLICT DO NOTHING", (_hash(key),)
            )

    def tenant(self, key: str) -> int | None:
        with self.pool.connection() as db:
            row = db.execute("SELECT id FROM tenants WHERE key_hash = %s", (_hash(key),)).fetchone()
        return row[0] if row else None

    def take(self, tenant: int, rate: float, burst: int = 0) -> float:
        """0 if the tenant may ask now, which is counted; else the seconds until it may.

        `rate` requests a second, and up to `burst` at once after a pause. One row for each tenant
        and the database's clock, so that any number of service processes allow that together.
        """
        step = timedelta(seconds=1 / rate)
        slack = step * ((burst or max(1, round(rate))) - 1)
        said = {"tenant": tenant, "step": step, "slack": slack}
        with self.pool.connection() as db:
            counted = db.execute(
                "INSERT INTO buckets AS b (tenant, full_at)"
                " VALUES (%(tenant)s, clock_timestamp() + %(step)s)"
                " ON CONFLICT (tenant) DO UPDATE"
                " SET full_at = greatest(b.full_at, clock_timestamp()) + %(step)s"
                " WHERE b.full_at <= clock_timestamp() + %(slack)s",
                said,
            )
            if counted.rowcount:
                return 0.0
            row = db.execute(
                "SELECT extract(epoch FROM full_at - clock_timestamp() - %(slack)s)::float8"
                " FROM buckets WHERE tenant = %(tenant)s",
                said,
            ).fetchone()
        assert row
        return max(0.001, float(row[0]))

    def set_quota(self, tenant: int, quota: int | None) -> None:
        """Give a tenant a limit of its own, 0 for none; None goes back to the default."""
        with self.pool.connection() as db:
            db.execute("UPDATE tenants SET quota_bytes = %s WHERE id = %s", (quota, tenant))

    def usage(self, tenant: int) -> tuple[int, int]:
        """The bytes that count towards the tenant's limit, and the limit (0 for none)."""
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT coalesce(quota_bytes, %s) FROM tenants WHERE id = %s", (self.quota, tenant)
            ).fetchone()
            used = db.execute(_USED, {"tenant": tenant}).fetchone()
        assert row
        assert used
        return int(used[0]), row[0]

    def missing(self, tenant: int, chunks: Collection[bytes]) -> set[bytes]:
        """Those of `chunks` that are not stored.

        A pack that holds one of the others counts as new again, so that garbage collection leaves
        it to the save that asked.
        """
        with self.pool.connection() as db:
            known = db.execute(
                f"WITH found AS (SELECT c.id, c.pack FROM {STORED}),"
                # locked in one order, so that two saves cannot deadlock
                " held AS (SELECT id FROM packs WHERE tenant = %(tenant)s"
                "  AND id IN (SELECT pack FROM found) ORDER BY id FOR NO KEY UPDATE),"
                " renewed AS (UPDATE packs SET created_at = now()"
                "  WHERE tenant = %(tenant)s AND id IN (SELECT id FROM held) RETURNING id)"
                " SELECT found.id FROM found JOIN renewed ON renewed.id = found.pack",
                {"tenant": tenant, "ids": list(chunks)},
            )
            return set(chunks) - {row[0] for row in known}

    def renew(self, tenant: int, snapshot: str) -> bool:
        """Count the packs of a snapshot as new again, so that they outlive a save that follows
        it, even if the snapshot is deleted meanwhile."""
        with self.pool.connection() as db:
            db.execute(
                "WITH held AS (SELECT p.id FROM snapshot_packs s"
                "  JOIN packs p ON p.tenant = s.tenant AND p.id = s.pack"
                "  WHERE s.tenant = %(tenant)s AND s.snapshot = %(snapshot)s"
                "  ORDER BY p.id FOR NO KEY UPDATE OF p)"
                " UPDATE packs SET created_at = now()"
                " WHERE tenant = %(tenant)s AND id IN (SELECT id FROM held)",
                {"tenant": tenant, "snapshot": snapshot},
            )
            there = db.execute(
                "SELECT 1 FROM snapshots WHERE tenant = %s AND id = %s", (tenant, snapshot)
            ).fetchone()
        return there is not None

    def start_uploads(self, tenant: int, sizes: list[int]) -> list[str]:
        """Names for objects of these sizes, which count towards the quota from now on."""
        objects = [f"{tenant}/packs/{uuid.uuid4().hex}" for _ in sizes]
        self._reserve(tenant, objects, sizes)
        return objects

    def expect(self, tenant: int, object_: str, size: int) -> None:
        """Note an object the server is about to write, so that it is removed if that fails."""
        self._reserve(tenant, [object_], [size])

    def _reserve(self, tenant: int, objects: list[str], sizes: list[int]) -> None:
        with self.pool.connection() as db:
            # The row is locked until this commits, so that two requests cannot both take the
            # last room.
            row = db.execute(
                "SELECT coalesce(quota_bytes, %s) FROM tenants WHERE id = %s FOR NO KEY UPDATE",
                (self.quota, tenant),
            ).fetchone()
            assert row
            if quota := row[0]:
                used = db.execute(_USED, {"tenant": tenant}).fetchone()
                assert used
                if used[0] + sum(sizes) > quota:
                    raise OverQuotaError(
                        f"quota exceeded: {used[0]} of {quota} bytes are taken and"
                        f" {sum(sizes)} more are wanted"
                    )
            db.execute(
                "INSERT INTO uploads (object, tenant, size)"
                " SELECT object, %s, size FROM unnest(%s::text[], %s::bigint[])"
                " AS new (object, size)",
                (tenant, objects, sizes),
            )

    def add_pack(self, tenant: int, pack: NewPack) -> None:
        """Make an uploaded pack known. Doing it twice changes nothing."""
        with self.pool.connection() as db:
            started = db.execute(
                "DELETE FROM uploads WHERE object = %s AND tenant = %s AND size = %s",
                (pack.object, tenant, pack.size),
            )
            if not started.rowcount:
                known = db.execute(
                    "SELECT 1 FROM packs WHERE object = %s AND tenant = %s", (pack.object, tenant)
                )
                if known.fetchone():
                    return
                # A pack whose bytes were stored already: told again after a lost answer.
                spare = db.execute("SELECT 1 FROM garbage WHERE object = %s", (pack.object,))
                if spare.fetchone():
                    return
                raise UnknownObjectError(pack.object)
            added = db.execute(
                "INSERT INTO packs (tenant, id, object, size) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (tenant, pack.id, pack.object, pack.size),
            )
            if not added.rowcount:  # the same bytes came twice, so the second object is not needed
                db.execute("INSERT INTO garbage VALUES (%s)", (pack.object,))
                return
            places = pack.places.items()
            db.execute(
                "INSERT INTO chunks"
                " SELECT %s, id, %s, frame_start, frame_length, chunk_offset, size"
                " FROM unnest(%s::bytea[], %s::int[], %s::int[], %s::int[], %s::int[])"
                " AS new (id, frame_start, frame_length, chunk_offset, size)"
                " ORDER BY id ON CONFLICT DO NOTHING",  # one order, so that two cannot deadlock
                (
                    tenant,
                    pack.id,
                    [chunk for chunk, _ in places],
                    [p.start for _, p in places],
                    [p.length for _, p in places],
                    [p.offset for _, p in places],
                    [p.size for _, p in places],
                ),
            )

    def locate(
        self, tenant: int, chunks: Collection[bytes]
    ) -> tuple[dict[bytes, Place], dict[bytes, str]]:
        """The place of each chunk, and the object of each pack."""
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT c.id, c.pack, frame_start, frame_length, chunk_offset, c.size, p.object"
                f" FROM {STORED} JOIN packs p ON p.tenant = c.tenant AND p.id = c.pack",
                {"tenant": tenant, "ids": list(chunks)},
            ).fetchall()
        places = {row[0]: Place(*row[1:6]) for row in rows}
        if lost := set(chunks) - places.keys():
            raise MissingChunksError(lost)
        return places, {row[1]: row[6] for row in rows}

    def tree(self, tenant: int, workspace: str, snapshot: str) -> bytes | None:
        """The hash of the tree of a snapshot of this workspace."""
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT tree FROM snapshots WHERE tenant = %s AND workspace = %s AND id = %s",
                (tenant, workspace, snapshot),
            ).fetchone()
        return row[0] if row else None

    def check(self, tenant: int, manifest: Manifest) -> list[bytes]:
        """The packs that hold the files of a manifest, once all of its chunks are stored and add
        up to the size of each file.

        Nothing here keeps the packs from being collected: `commit` fails if one is gone by then.
        """
        chunks = {chunk for file in manifest.files() for chunk in file.chunks}
        ids = sorted(chunks)  # neighbours in the index are read once
        step = len(ids) if len(ids) < MANY else len(ids) // LOOKUPS + 1
        ranges = [ids[at : at + step] for at in range(0, len(ids), step or 1)]

        def stored(part: list[bytes]) -> list[tuple[bytes, bytes, int]]:
            with self.pool.connection() as db:
                return db.execute(
                    f"SELECT c.id, c.pack, c.size FROM {STORED}",
                    {"tenant": tenant, "ids": part},
                    binary=True,  # or every one of 100,000 ids is written out and read as hex
                ).fetchall()

        found = map(stored, ranges) if len(ranges) < 2 else self.lookups.map(stored, ranges)
        sizes, packs = {}, set()
        for rows in found:
            for chunk, pack, size in rows:
                sizes[chunk] = size
                packs.add(pack)
        if lost := chunks - sizes.keys():
            raise MissingChunksError(lost)
        for file in manifest.files():
            if sum(sizes[c] for c in file.chunks) != file.size:
                raise CorruptError("the chunks of a file do not add up to its size")
        return sorted(packs)

    def commit(
        self,
        tenant: int,
        workspace: str,
        snapshot: str,
        manifest: Manifest,
        object_: str,
        packs: list[bytes],
        *,
        parent: str = "",
        note: str = "",
        tree: bytes = b"",
        stored: int = 0,
        fence: int | None = None,
        base: str = "",
    ) -> None:
        """Add a snapshot whose files are in `packs`, as `check` says. When it is there already,
        `object_` is garbage. `fence` is the token of the writer's lease, if it has one, and `base`
        the whole manifest that `object_` tells the difference from, if it does."""
        files = sum(1 for _ in manifest.files())
        try:
            with self.pool.connection() as db:
                _may_write(db, tenant, workspace, fence)
                if base:
                    _keep_base(db, tenant, base)
                added = db.execute(
                    "INSERT INTO snapshots (tenant, id, workspace, object, files, bytes, parent,"
                    " note, tree, stored, base)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (tenant, id) DO NOTHING",
                    (
                        tenant,
                        snapshot,
                        workspace,
                        object_,
                        files,
                        manifest.size(),
                        parent,
                        note,
                        tree,
                        stored,
                        base,
                    ),
                )
                db.execute("DELETE FROM uploads WHERE object = %s", (object_,))
                if not added.rowcount:  # it was there already, so this object is not needed
                    db.execute("INSERT INTO garbage VALUES (%s)", (object_,))
                else:
                    db.execute(
                        "INSERT INTO snapshot_packs SELECT %s, %s, unnest(%s::bytea[])",
                        (tenant, snapshot, packs),
                    )
        except errors.ForeignKeyViolation as e:  # a pack was collected at the same moment
            chunks = {chunk for file in manifest.files() for chunk in file.chunks}
            raise MissingChunksError(chunks) from e

    def lease(
        self, tenant: int, workspace: str, holder: str, seconds: float, token: int | None = None
    ) -> int:
        """Take a workspace for `seconds`, or renew it under `token`; the token of the lease.

        A lease that has run out is anyone's. Each new holder gets a higher token. To renew, the
        token has to be the one that was given: whoever lost the lease in between is not to go on
        as if nothing had happened.
        """
        said = {
            "tenant": tenant,
            "workspace": workspace,
            "holder": holder,
            "for": timedelta(seconds=seconds),
            "token": token,
        }
        with self.pool.connection() as db:
            if token is None:
                row = db.execute(
                    "INSERT INTO leases AS l (tenant, workspace, holder, token, expires_at)"
                    " VALUES (%(tenant)s, %(workspace)s, %(holder)s, 1, now() + %(for)s)"
                    " ON CONFLICT (tenant, workspace) DO UPDATE SET holder = excluded.holder,"
                    "  token = l.token + (l.holder <> excluded.holder)::int,"
                    "  expires_at = excluded.expires_at"
                    " WHERE l.holder = excluded.holder OR l.expires_at <= now()"
                    " RETURNING token",
                    said,
                ).fetchone()
            else:
                row = db.execute(
                    "UPDATE leases SET expires_at = now() + %(for)s WHERE tenant = %(tenant)s"
                    " AND workspace = %(workspace)s AND holder = %(holder)s AND token = %(token)s"
                    " RETURNING token",
                    said,
                ).fetchone()
            if row:
                return int(row[0])
            other = db.execute(
                "SELECT holder FROM leases WHERE tenant = %(tenant)s AND workspace = %(workspace)s",
                said,
            ).fetchone()
        raise LeasedError(f"{workspace} is held by {other[0] if other else 'no one any more'}")

    def release(self, tenant: int, workspace: str, holder: str) -> None:
        """Give a lease up before it runs out."""
        with self.pool.connection() as db:
            db.execute(
                "UPDATE leases SET expires_at = now()"
                " WHERE tenant = %s AND workspace = %s AND holder = %s",
                (tenant, workspace, holder),
            )

    def manifest(self, tenant: int, snapshot: str) -> tuple[str, str] | None:
        """The object of a snapshot's manifest, and the one it differs from, if any."""
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT object, base FROM snapshots WHERE tenant = %s AND id = %s",
                (tenant, snapshot),
            ).fetchone()
        return (row[0], row[1]) if row else None

    def snapshots(self, tenant: int, workspace: str) -> list[SnapshotInfo]:
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT id, files, bytes, extract(epoch FROM created_at)::float8, parent, note,"
                " pinned FROM snapshots"
                " WHERE tenant = %s AND workspace = %s ORDER BY created_at DESC LIMIT 1000",
                (tenant, workspace),
            )
            return [SnapshotInfo(*row) for row in rows]

    def pin(self, tenant: int, snapshot: str, pinned: bool) -> bool:
        with self.pool.connection() as db:
            return bool(
                db.execute(
                    "UPDATE snapshots SET pinned = %s WHERE tenant = %s AND id = %s",
                    (pinned, tenant, snapshot),
                ).rowcount
            )

    def delete(self, tenant: int, snapshot: str) -> bool:
        """Remove a snapshot. A whole manifest that others differ from stays for them, and goes
        with the last of them."""
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT object, base, stored FROM snapshots WHERE tenant = %s AND id = %s"
                " FOR UPDATE",
                (tenant, snapshot),
            ).fetchone()
            if not row:
                return False
            object_, base, stored = row
            # One at a time among all who build on the same manifest, so that the last one sees
            # that it is the last.
            db.execute("SELECT pg_advisory_xact_lock(7262, hashtext(%s))", (base or object_,))
            db.execute("DELETE FROM snapshots WHERE tenant = %s AND id = %s", (tenant, snapshot))
            built = "SELECT 1 FROM snapshots WHERE base = %s LIMIT 1"
            if not base and db.execute(built, (object_,)).fetchone():
                db.execute("INSERT INTO keyframes VALUES (%s, %s, %s)", (object_, tenant, stored))
                return True
            db.execute("INSERT INTO garbage VALUES (%s)", (object_,))
            if base and not db.execute(built, (base,)).fetchone():
                db.execute(
                    "WITH last AS (DELETE FROM keyframes WHERE object = %s RETURNING object)"
                    " INSERT INTO garbage SELECT object FROM last",
                    (base,),
                )
        return True

    def base_of(self, tenant: int, snapshot: str) -> str:
        """The whole manifest to tell what follows `snapshot` as a difference from."""
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT CASE base WHEN '' THEN object ELSE base END FROM snapshots"
                " WHERE tenant = %s AND id = %s",
                (tenant, snapshot),
            ).fetchone()
        return row[0] if row else ""

    def collect(self, older_than: timedelta) -> list[str]:
        """Forget packs that no snapshot needs and uploads nobody finished.

        Returns the objects to remove. A pack is safe for `older_than` after
        its upload, or after a save last asked about it. That has to be longer than any save takes,
        because its snapshot is only committed at the end.
        """
        try:
            with self.pool.connection() as db:
                db.execute(
                    "WITH dead AS (DELETE FROM packs p WHERE created_at < now() - %(age)s"
                    "  AND NOT EXISTS (SELECT FROM snapshot_packs s"
                    "                  WHERE s.tenant = p.tenant AND s.pack = p.id)"
                    "  RETURNING object),"
                    " stale AS (DELETE FROM uploads WHERE created_at < now() - %(age)s"
                    "  RETURNING object)"
                    " INSERT INTO garbage SELECT object FROM dead UNION SELECT object FROM stale",
                    {"age": older_than},
                )
        except (errors.ForeignKeyViolation, errors.DeadlockDetected):
            pass  # a snapshot took one of the packs just now: nothing was removed, try next time
        with self.pool.connection() as db:
            due = db.execute("SELECT object FROM garbage WHERE not_before <= now() LIMIT 1000")
            return [row[0] for row in due]

    def repackable(self, older_than: timedelta) -> list[tuple[int, list[tuple[bytes, str, int]]]]:
        """For each tenant, the id, object and size of every pack that some snapshot holds and
        that no save has uploaded or asked about within `older_than`, in the order written."""
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT tenant, id, object, size FROM packs p WHERE created_at < now() - %s"
                " AND EXISTS (SELECT FROM snapshot_packs s"
                "             WHERE s.tenant = p.tenant AND s.pack = p.id)"
                " ORDER BY tenant, created_at, id",
                (older_than,),
            ).fetchall()
        found: dict[int, list[tuple[bytes, str, int]]] = {}
        for tenant, pack, object_, size in rows:
            found.setdefault(tenant, []).append((pack, object_, size))
        return list(found.items())

    def holders(self, tenant: int, packs: Collection[bytes]) -> list[tuple[str, str, str]]:
        """Id, manifest object and base of every snapshot that holds one of `packs`."""
        with self.pool.connection() as db:
            return db.execute(
                "SELECT id, object, base FROM snapshots WHERE tenant = %(tenant)s AND id IN"
                " (SELECT snapshot FROM snapshot_packs"
                "  WHERE tenant = %(tenant)s AND pack = ANY(%(packs)s))",
                {"tenant": tenant, "packs": list(packs)},
            ).fetchall()

    def start_move(self, tenant: int, size: int) -> str:
        """A name for a pack the service writes itself. It does not count towards a limit that the
        move is about to get the tenant further below."""
        name = f"{tenant}/packs/{uuid.uuid4().hex}"
        with self.pool.connection() as db:
            db.execute(
                "INSERT INTO uploads (object, tenant, size) VALUES (%s, %s, %s)",
                (name, tenant, size),
            )
        return name

    def move(
        self,
        tenant: int,
        old: list[bytes],
        new: NewPack | None,
        holding: list[str],
        seen: set[str],
        older_than: timedelta,
        keep: timedelta,
    ) -> bool:
        """Put `new` in the place of the packs `old`, in one transaction: the chunks it holds are
        found there from now on, and `holding` are the snapshots that need it. Without `new`,
        nothing in `old` is needed. Changes nothing and says no if a save has asked about one of
        them, or a snapshot not among `seen` has come to hold one."""
        try:
            with self.pool.connection() as db:
                # Against a commit that is about to hold one of them, and a save that asks.
                locked = db.execute(
                    "SELECT object FROM packs WHERE tenant = %s AND id = ANY(%s)"
                    " AND created_at < now() - %s ORDER BY id FOR UPDATE",
                    (tenant, old, older_than),
                ).fetchall()
                if len(locked) != len(old):
                    raise _NotNowError
                now_holding = db.execute(
                    "SELECT DISTINCT snapshot FROM snapshot_packs"
                    " WHERE tenant = %s AND pack = ANY(%s)",
                    (tenant, old),
                )
                if not seen.issuperset(row[0] for row in now_holding):
                    raise _NotNowError
                if new:
                    _replace(db, tenant, old, new, holding)
                db.execute(
                    "DELETE FROM snapshot_packs WHERE tenant = %s AND pack = ANY(%s)", (tenant, old)
                )
                db.execute("DELETE FROM packs WHERE tenant = %s AND id = ANY(%s)", (tenant, old))
                db.execute(
                    "INSERT INTO garbage SELECT object, now() + %s FROM unnest(%s::text[])"
                    " AS gone (object)",
                    (keep, [row[0] for row in locked]),
                )
        except (_NotNowError, errors.ForeignKeyViolation, errors.DeadlockDetected):
            if new:  # written for nothing
                with self.pool.connection() as db:
                    db.execute("DELETE FROM uploads WHERE object = %s", (new.object,))
                    db.execute(
                        "INSERT INTO garbage (object) VALUES (%s) ON CONFLICT DO NOTHING",
                        (new.object,),
                    )
            return False
        return True

    def totals(self) -> dict[str, int]:
        """How much of everything there is, for all tenants together."""
        tables = ("tenants", "snapshots", "packs", "uploads", "garbage")
        asked = ", ".join(f"(SELECT count(*) FROM {table})" for table in tables)
        with self.pool.connection() as db:
            row = db.execute(
                f"SELECT {asked}, (SELECT coalesce(sum(size), 0) FROM packs)::bigint"
            ).fetchone()
        assert row
        return dict(zip((*tables, "pack_bytes"), row, strict=True))

    def every_snapshot(self) -> list[tuple[int, str, str, str, str, str]]:
        """Tenant, id, workspace, parent, manifest object and base of every snapshot."""
        with self.pool.connection() as db:
            return db.execute(
                "SELECT tenant, id, workspace, parent, object, base FROM snapshots ORDER BY 1, 3, 2"
            ).fetchall()

    def every_pack(self) -> list[tuple[int, bytes, str, int]]:
        """Tenant, id, object and size of every pack."""
        with self.pool.connection() as db:
            return db.execute("SELECT tenant, id, object, size FROM packs ORDER BY 1, 2").fetchall()

    def chunks_of(self, tenant: int, pack: bytes) -> list[tuple[bytes, Place]]:
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT id, frame_start, frame_length, chunk_offset, size FROM chunks"
                " WHERE pack = %s AND tenant = %s",
                (pack, tenant),
            ).fetchall()
        return [(row[0], Place(pack, *row[1:])) for row in rows]

    def holding(self, tenant: int, snapshot: str) -> set[bytes]:
        """The packs that garbage collection keeps for this snapshot."""
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT pack FROM snapshot_packs WHERE tenant = %s AND snapshot = %s",
                (tenant, snapshot),
            )
            return {row[0] for row in rows}

    def spoken_for(self) -> tuple[set[str], set[str]]:
        """The objects a snapshot needs or may come to need, and those waiting to be removed."""
        with self.pool.connection() as db:
            kept = db.execute(
                "SELECT object FROM packs UNION ALL SELECT object FROM snapshots"
                " UNION ALL SELECT object FROM uploads UNION ALL SELECT object FROM keyframes"
            )
            objects = {row[0] for row in kept}
            return objects, {row[0] for row in db.execute("SELECT object FROM garbage")}

    def unneeded(self) -> tuple[int, int]:
        """How many packs no snapshot needs, and their bytes."""
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT count(*), coalesce(sum(size), 0)::bigint FROM packs p WHERE NOT EXISTS"
                " (SELECT FROM snapshot_packs s WHERE s.tenant = p.tenant AND s.pack = p.id)"
            ).fetchone()
        assert row
        return row[0], row[1]

    def removed(self, objects: list[str]) -> None:
        with self.pool.connection() as db:
            db.execute("DELETE FROM garbage WHERE object = ANY(%s)", (objects,))


def _replace(
    db: Connection[tuple[Any, ...]],
    tenant: int,
    old: list[bytes],
    new: NewPack,
    holding: list[str],
) -> None:
    """Make `new` known and point the chunks it holds, until now in `old`, at it."""
    if not db.execute("DELETE FROM uploads WHERE object = %s", (new.object,)).rowcount:
        raise _NotNowError  # collection took it for abandoned
    added = db.execute(
        "INSERT INTO packs (tenant, id, object, size) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT DO NOTHING",
        (tenant, new.id, new.object, new.size),
    )
    if not added.rowcount:
        raise _NotNowError
    places = list(new.places.items())
    moved = db.execute(
        "UPDATE chunks c SET pack = %s, frame_start = n.frame_start,"
        " frame_length = n.frame_length, chunk_offset = n.chunk_offset"
        " FROM unnest(%s::bytea[], %s::int[], %s::int[], %s::int[])"
        " AS n (id, frame_start, frame_length, chunk_offset)"
        " WHERE c.tenant = %s AND c.id = n.id AND c.pack = ANY(%s)",
        (
            new.id,
            [chunk for chunk, _ in places],
            [p.start for _, p in places],
            [p.length for _, p in places],
            [p.offset for _, p in places],
            tenant,
            old,
        ),
    )
    if moved.rowcount != len(places):
        raise _NotNowError
    db.execute(
        "INSERT INTO snapshot_packs SELECT %s, unnest(%s::text[]), %s", (tenant, holding, new.id)
    )


def _keep_base(db: Connection[tuple[Any, ...]], tenant: int, base: str) -> None:
    """Make sure that `base` is still there, and stays until this transaction is done."""
    db.execute("SELECT pg_advisory_xact_lock_shared(7262, hashtext(%s))", (base,))
    if not db.execute(
        "SELECT 1 FROM snapshots WHERE object = %(base)s AND tenant = %(tenant)s"
        " UNION ALL SELECT 1 FROM keyframes WHERE object = %(base)s AND tenant = %(tenant)s",
        {"base": base, "tenant": tenant},
    ).fetchone():
        raise BaseGoneError(base)


def _may_write(
    db: Connection[tuple[Any, ...]], tenant: int, workspace: str, fence: int | None
) -> None:
    """Refuse a commit that a lease rules out. The row stays locked until the commit is done, so
    that no one takes the workspace in between. A folder's conversations are under its lease."""
    base = workspace.removesuffix(CONVERSATIONS)
    row = db.execute(
        "SELECT holder, token, expires_at > now() FROM leases"
        " WHERE tenant = %s AND workspace = %s FOR SHARE",
        (tenant, base),
    ).fetchone()
    if row is None:
        return
    holder, token, held = row
    if fence is not None and fence != token:
        raise LeasedError(f"{base} was taken over, by {holder}: this writer's lease is gone")
    if fence is None and held:
        raise LeasedError(f"{base} is held by {holder}")


def _hash(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()
