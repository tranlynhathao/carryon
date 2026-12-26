"""Writing again the packs that are mostly dead weight.

A pack stays as long as one of its chunks is needed, so after old snapshots are removed much of
what is stored belongs to none. The chunks still needed are moved into new packs, the snapshots
are told where they are, and the old objects are removed once nobody can still be reading them.

A frame that holds only needed chunks is copied as it is, and so is one that a client encrypted,
which the service cannot open: of an encrypted pack only whole frames can be left behind.

Saves may run meanwhile, under the rule that garbage collection has: a pack that was uploaded or
asked about within `older_than` is left alone. Each move is one transaction, so that stopping at
any point leaves every snapshot whole, and at most an upload that collection removes later.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

import zstandard

from . import packs
from .catalog import Catalog
from .chunks import digest
from .remote import Pack, Place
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
        needs, opaque = _needed(catalog, store, tenant, {pack for pack, _, _ in candidates})
        wanted = set[bytes]().union(*needs.values())
        chosen = []
        for pack, name, size in candidates:
            rows = catalog.chunks_of(tenant, pack)
            if _share(rows, wanted, opaque, size) < below:
                live = [(chunk, place) for chunk, place in rows if chunk in wanted]
                weight = sum(place.size for _, place in live)
                chosen.append(_Old(pack, name, size, live, weight))
        for batch in _batches(chosen):
            _move(catalog, store, tenant, batch, needs, opaque, older_than, keep, done)
    return done


def _needed(
    catalog: Catalog, store: Store, tenant: int, packs_: set[bytes]
) -> tuple[dict[str, set[bytes]], set[bytes]]:
    """For each snapshot that holds one of the packs, the chunks it names that are in one; and
    those of all of them that are encrypted."""
    # Each id is kept once, however many manifests name it.
    inside = {chunk: chunk for pack in packs_ for chunk, _ in catalog.chunks_of(tenant, pack)}
    needs, opaque = {}, set[bytes]()
    for snapshot, name, base in catalog.holders(tenant, packs_):
        manifest = Manifest.decode(whole(store, name, base))
        named = set[bytes]()
        for file in manifest.files():
            here = [inside[c] for c in file.chunks if c in inside]
            named.update(here)
            # Of an encrypted snapshot, all but its head and the parts of its manifest.
            if manifest.format != 1 and file.path not in (b"head", b"parts"):
                opaque.update(here)
        needs[snapshot] = named
    return needs, opaque


Frames = dict[tuple[int, int], dict[bytes, Place]]


def _frames(rows: list[tuple[bytes, Place]]) -> Frames:
    """Chunks by the frame they are in, in the order they lie in the pack."""
    frames: Frames = {}
    for chunk, place in sorted(rows, key=lambda row: (row[1].start, row[1].offset)):
        frames.setdefault((place.start, place.length), {})[chunk] = place
    return frames


def _share(
    rows: list[tuple[bytes, Place]], wanted: set[bytes], opaque: set[bytes], size: int
) -> float:
    """About how much of a pack of `size` bytes writing it again would keep."""
    kept = 0.0
    # A frame nothing points into any more counts for nothing: it is not among these.
    for (_, length), chunks in _frames(rows).items():
        live = sum(place.size for chunk, place in chunks.items() if chunk in wanted)
        if live and not opaque.isdisjoint(chunks):
            kept += length
        else:
            kept += length * live / max(sum(place.size for place in chunks.values()), 1)
    return kept / size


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


def _build(store: Store, batch: list[_Old], opaque: set[bytes]) -> Pack:
    """One pack of the live chunks of the old ones. Chunks taken out of a frame are checked
    against their ids; a frame copied whole is what it was."""
    body = bytearray()
    places: dict[bytes, Place] = {}
    loose: list[tuple[bytes, bytes]] = []
    for old in batch:
        if not old.live:
            continue
        data = memoryview(store.read(old.object))
        for (start, length), chunks in _frames(old.live).items():
            frame = data[start : start + length]
            if not opaque.isdisjoint(chunks) or zstandard.frame_content_size(frame) == sum(
                place.size for place in chunks.values()
            ):
                for chunk, p in chunks.items():
                    places[chunk] = Place(b"", len(body), length, p.offset, p.size)
                body += frame
            else:  # some of it is dead: the rest is packed afresh
                loose += packs.unpack(frame, chunks)
    if loose:
        packed = packs.build(loose)
        for chunk, p in packed.places.items():
            places[chunk] = Place(b"", len(body) + p.start, p.length, p.offset, p.size)
        body += packed.body
    name = digest(bytes(body))
    return Pack(
        name,
        bytes(body),
        {c: Place(name, p.start, p.length, p.offset, p.size) for c, p in places.items()},
    )


def _move(
    catalog: Catalog,
    store: Store,
    tenant: int,
    batch: list[_Old],
    needs: dict[str, set[bytes]],
    opaque: set[bytes],
    older_than: timedelta,
    keep: timedelta,
    done: Repacked,
) -> None:
    new: NewPack | None = None
    holding: list[str] = []
    if any(old.live for old in batch):
        try:
            built = _build(store, batch, opaque)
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
