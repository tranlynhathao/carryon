"""Writing again the packs that are mostly dead weight.

A pack stays as long as one of its chunks is needed, so after old snapshots are removed much of
what is stored belongs to none. The chunks still needed are moved into new packs, the snapshots
are told where they are, and the old objects are removed once nobody can still be reading them.

Saves may run meanwhile, under the rule that garbage collection has: a pack that was uploaded or
asked about within `older_than` is left alone. Each move is one transaction, so that stopping at
any point leaves every snapshot whole, and at most an upload that collection removes later.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

from . import packs
from .catalog import Catalog
from .remote import Place
from .server import Store, whole
from .tree import Manifest
from .wire import NewPack

log = logging.getLogger("carryon")


@dataclass
class Repacked:
    packs: int = 0
    """Packs that were written again."""
    into: int = 0
    before: int = 0
    """Bytes of the packs that were written again."""
    after: int = 0
    """Bytes of what was written in their place."""
    left: int = 0
    """Packs that a save or a removal touched meanwhile, or that are damaged: for another time."""


@dataclass
class _Old:
    pack: bytes
    object: str
    size: int
    live: list[tuple[bytes, Place]]
    weight: int
    """Bytes of the chunks to move, before compression."""


def repack(
    catalog: Catalog, store: Store, older_than: timedelta, keep: timedelta, below: float
) -> Repacked:
    """Write again each pack of which less than the share `below` is still needed. The objects
    that were replaced stay for `keep`."""
    done = Repacked()
    for tenant, candidates in catalog.repackable(older_than):
        needs = _needed(catalog, store, tenant, {pack for pack, _, _ in candidates})
        wanted = set[bytes]().union(*needs.values())
        chosen = []
        for pack, name, size in candidates:
            rows = catalog.chunks_of(tenant, pack)
            live = [(chunk, place) for chunk, place in rows if chunk in wanted]
            if _share(rows, wanted, size) < below:
                weight = sum(place.size for _, place in live)
                chosen.append(_Old(pack, name, size, live, weight))
        for batch in _batches(chosen):
            _move(catalog, store, tenant, batch, needs, older_than, keep, done)
    return done


def _needed(
    catalog: Catalog, store: Store, tenant: int, packs_: set[bytes]
) -> dict[str, set[bytes]]:
    """For each snapshot that holds one of the packs, the chunks it names that are in one."""
    # Each id is kept once, however many manifests name it.
    inside = {chunk: chunk for pack in packs_ for chunk, _ in catalog.chunks_of(tenant, pack)}
    needs = {}
    for snapshot, name, base in catalog.holders(tenant, packs_):
        files = Manifest.decode(whole(store, name, base)).files()
        needs[snapshot] = {inside[c] for file in files for c in file.chunks if c in inside}
    return needs


def _share(rows: list[tuple[bytes, Place]], wanted: set[bytes], size: int) -> float:
    """About how much of a pack of `size` bytes holds chunks that are wanted."""
    frames: dict[tuple[int, int], tuple[int, int]] = {}
    for chunk, place in rows:
        live, all_ = frames.get((place.start, place.length), (0, 0))
        key = (place.start, place.length)
        frames[key] = (live + place.size * (chunk in wanted), all_ + place.size)
    # A frame nothing points into any more counts for nothing: it is not among these.
    return sum(length * live / max(all_, 1) for (_, length), (live, all_) in frames.items()) / size


def _batches(chosen: list[_Old]) -> Iterator[list[_Old]]:
    """Old packs whose chunks fit in one new pack together, in the order they were written."""
    batch: list[_Old] = []
    weight = 0
    for old in chosen:
        if batch and weight + old.weight > packs.PACK:
            yield batch
            batch, weight = [], 0
        batch.append(old)
        weight += old.weight
    if batch:
        yield batch


def _chunks(store: Store, batch: list[_Old]) -> Iterator[tuple[bytes, bytes]]:
    """The chunks to move, each checked against its id."""
    for old in batch:
        if not old.live:
            continue
        body = memoryview(store.read(old.object))
        frames: dict[tuple[int, int], dict[bytes, Place]] = {}
        for chunk, place in sorted(old.live, key=lambda x: (x[1].start, x[1].offset)):
            frames.setdefault((place.start, place.length), {})[chunk] = place
        for (start, length), chunks in frames.items():
            yield from packs.unpack(body[start : start + length], chunks)


def _move(
    catalog: Catalog,
    store: Store,
    tenant: int,
    batch: list[_Old],
    needs: dict[str, set[bytes]],
    older_than: timedelta,
    keep: timedelta,
    done: Repacked,
) -> None:
    new: NewPack | None = None
    holding: list[str] = []
    if any(old.live for old in batch):
        try:
            built = packs.build(_chunks(store, batch))
        except Exception:  # damaged or gone: `check --data` says which
            log.exception("could not read a pack to write it again")
            done.left += len(batch)
            return
        name = catalog.start_move(tenant, len(built.body))
        store.write(name, built.body)
        new = NewPack(built.id, name, len(built.body), built.places)
        holding = [s for s, chunks in needs.items() if not chunks.isdisjoint(built.places)]
    old = [o.pack for o in batch]
    if not catalog.move(tenant, old, new, holding, set(needs), older_than, keep):
        done.left += len(batch)
        return
    done.packs += len(batch)
    done.before += sum(o.size for o in batch)
    if new:
        done.into += 1
        done.after += new.size
