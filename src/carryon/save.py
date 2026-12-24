"""Saving: find what changed, ask what is missing, and send that in packs."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import msgspec

from . import packs
from .chunks import digest, read_chunks
from .index import Index, keep_manifest, kept_manifest, one_at_a_time
from .remote import MissingChunksError, Remote
from .tree import Entry, Found, Manifest, Stamp, scan

TRIES = 4


class WorkspaceChangedError(RuntimeError):
    """Files kept changing while they were being saved."""


class _ChangedError(Exception):
    """A file changed between two reads of it."""


class Source(msgspec.Struct, frozen=True):
    """Where a chunk can be read in the workspace."""

    path: bytes
    offset: int
    size: int


class Saved(msgspec.Struct):
    snapshot: str = ""
    files: int = 0
    read: int = 0
    """Files whose contents had to be read."""
    packs: int = 0
    sent: int = 0
    """Bytes uploaded, after compression."""
    seconds: dict[str, float] = {}


def _plan(wanted: dict[bytes, Source]) -> Iterator[list[tuple[bytes, Source]]]:
    """Chunks that go into one pack. They stay in the order of the tree: files that are restored
    together lie together."""
    group: list[tuple[bytes, Source]] = []
    size = 0
    for chunk, source in wanted.items():
        if group and size + source.size > packs.PACK:
            yield group
            group, size = [], 0
        group.append((chunk, source))
        size += source.size
    if group:
        yield group


def _holds(entry: Entry) -> bool:
    """Whether the contents are this entry's to read: a further hard link has another's."""
    return entry.kind == "file" and not entry.target


@one_at_a_time
def save(
    root: Path,
    remote: Remote,
    *,
    ignore: frozenset[bytes] = frozenset(),
    note: str = "",
    workers: int = 8,
) -> Saved:
    """Save the workspace below `root`. Only new contents are read and sent.

    The snapshot follows the one the folder was last saved as or restored from. When nothing has
    changed since, that one is returned and `note` is dropped.
    """
    base = os.fsencode(root)
    index, report = Index.load(root), Saved()
    parent = index.snapshot
    clock = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        report.seconds[name] = report.seconds.get(name, 0) + now - clock
        clock = now

    def fingerprint(found: Found) -> list[tuple[bytes, int, int]] | None:
        path = os.path.join(base, found.entry.path)
        try:
            read = list(read_chunks(path))
            same = Stamp.of(os.lstat(path)) == found.stamp
        except FileNotFoundError:
            return None
        return read if same else None

    def send(group: list[tuple[bytes, Source]]) -> int:
        def read() -> Iterator[tuple[bytes, bytes]]:
            for chunk, source in group:
                try:
                    with open(os.path.join(base, source.path), "rb", buffering=0) as file:
                        data = os.pread(file.fileno(), source.size, source.offset)
                except FileNotFoundError as e:
                    raise _ChangedError from e
                if digest(data) != chunk:
                    raise _ChangedError
                yield chunk, data

        pack = packs.build(read())
        remote.upload(pack)
        return len(pack.body)

    with ThreadPoolExecutor(workers) as pool:
        for _ in range(TRIES):
            taken_ns = time.time_ns()
            found = scan(root, ignore)
            lap("scan")

            contents = {f.entry.path: index.chunks(f) for f in found if _holds(f.entry)}
            changed = [f for f in found if contents.get(f.entry.path, ()) is None]
            sources: dict[bytes, Source] = {}
            for file, read in zip(changed, pool.map(fingerprint, changed), strict=True):
                if read is None:
                    break
                path = file.entry.path
                contents[path] = tuple(chunk for chunk, _, _ in read)
                for chunk, offset, size in read:
                    sources.setdefault(chunk, Source(path, offset, size))
            report.read += len(changed)
            lap("read")
            if any(chunks is None for chunks in contents.values()):
                continue

            entries = tuple(
                msgspec.structs.replace(e, chunks=contents[e.target or e.path] or ())
                if e.kind == "file"
                else e
                for e in (f.entry for f in found)
            )
            # Every chunk the snapshot needs has to be kept from collection until the commit.
            # The parent's are kept by renewing it, which costs one small request.
            held = {c for _, chunks in index.files.values() for c in chunks}
            if held and not remote.renew(index.snapshot):
                held = set()
            ask = {c for chunks in contents.values() for c in chunks or ()} - held
            missing = remote.missing(ask) if ask else set()
            if missing - sources.keys():
                index = Index()  # the store lost chunks the index counts on: read everything
                continue
            lap("ask")
            groups = list(_plan({c: s for c, s in sources.items() if c in missing}))
            try:
                report.sent += sum(pool.map(send, groups))
                report.packs += len(groups)
                lap("send")
                manifest = Manifest(entries).encode()
                previous = kept_manifest(root, parent) if parent else b""
                report.snapshot = remote.commit(manifest, parent, note, previous)
            except _ChangedError:
                continue
            except MissingChunksError:
                if not index.files:
                    raise
                index = Index()  # the store lost chunks the index counts on: read everything
                continue
            lap("commit")
            stamps = {f.entry.path: f.stamp for f in found}
            files = {p: (stamps[p], c) for p, c in contents.items() if c is not None}
            Index(report.snapshot, taken_ns, files).store(root)
            keep_manifest(root, report.snapshot, manifest)
            report.files = sum(e.kind == "file" for e in entries)
            lap("index")
            return report
    raise WorkspaceChangedError(f"files in {root} changed during each of {TRIES} tries")
