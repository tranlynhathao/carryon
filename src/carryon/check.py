"""Whether every snapshot can still be restored, and what the store holds that nothing needs."""

from __future__ import annotations

import zstandard

from . import packs
from .catalog import Catalog
from .chunks import digest
from .remote import MissingChunksError, Place
from .server import Store, whole
from .tree import Manifest
from .wire import snapshot_id


class Found:
    def __init__(self) -> None:
        self.damaged: list[str] = []
        self.snapshots = self.packs = self.bytes = self.verified = 0
        self.unneeded = self.unneeded_bytes = 0
        self.waiting = self.orphans = self.orphan_bytes = 0


def check(catalog: Catalog, store: Store, *, data: bool = False) -> Found:
    """Look at every snapshot and pack. With `data`, download the packs and hash what they hold.

    Safe beside a running service: what is deleted while this looks is not reported.
    """
    found = Found()
    # Listed before the catalog is read, so that what a save writes meanwhile is spoken for.
    objects = dict(store.every())
    for tenant, pack, name, size in catalog.every_pack():
        found.packs += 1
        found.bytes += size
        problem = _pack(catalog, store, found, tenant, pack, name, size, data=data)
        if problem and any(row[2] == name for row in catalog.every_pack()):  # not collected since
            found.damaged.append(f"tenant {tenant}, pack {pack.hex()[:12]}: {problem}")
    for tenant, snapshot, workspace, parent, name, base in catalog.every_snapshot():
        found.snapshots += 1
        problem = _snapshot(catalog, store, tenant, snapshot, workspace, parent, name, base)
        if problem and catalog.manifest(tenant, snapshot):  # not deleted meanwhile
            found.damaged.append(
                f"tenant {tenant}, snapshot {snapshot[:12]} of {workspace}: {problem}"
            )
    found.unneeded, found.unneeded_bytes = catalog.unneeded()
    kept, waiting = catalog.spoken_for()
    orphans = objects.keys() - kept - waiting
    found.waiting = len(waiting)
    found.orphans, found.orphan_bytes = len(orphans), sum(objects[o] for o in orphans)
    return found


def _snapshot(
    catalog: Catalog,
    store: Store,
    tenant: int,
    snapshot: str,
    workspace: str,
    parent: str,
    name: str,
    base: str,
) -> str:
    """What is wrong with a snapshot, if anything."""
    if any(store.size(needed) is None for needed in (name, base) if needed):
        return "its manifest is gone"
    try:
        raw = whole(store, name, base)
        if snapshot_id(workspace, parent, raw) != snapshot:
            return "its manifest is not the one that was saved"
        needed = catalog.check(tenant, Manifest.decode(raw))
    except MissingChunksError as e:
        return f"{len(e.chunks)} of its chunks are not stored"
    except (ValueError, zstandard.ZstdError) as e:
        return f"its manifest cannot be read: {e}"
    if lost := set(needed) - catalog.holding(tenant, snapshot):
        return f"{len(lost)} of its packs are not kept from garbage collection"
    return ""


def _pack(
    catalog: Catalog,
    store: Store,
    found: Found,
    tenant: int,
    pack: bytes,
    name: str,
    size: int,
    *,
    data: bool,
) -> str:
    if not data:
        there = store.size(name)
        if there is None:
            return "its object is gone"
        return "" if there == size else f"its object has {there} bytes, not {size}"
    body = store.find(name)
    if body is None:
        return "its object is gone"
    if digest(body) != pack:
        return "its object does not have the bytes that were uploaded"
    frames: dict[tuple[int, int], dict[bytes, Place]] = {}
    for chunk, place in catalog.chunks_of(tenant, pack):
        frames.setdefault((place.start, place.length), {})[chunk] = place
    for (start, length), chunks in frames.items():
        frame = body[start : start + length]
        if not frame.startswith(zstandard.FRAME_HEADER):
            continue  # encrypted by the client: the hash of the pack is what can be checked
        try:
            found.verified += sum(1 for _ in packs.unpack(frame, chunks))
        except (ValueError, zstandard.ZstdError) as e:
            return str(e)
    return ""
