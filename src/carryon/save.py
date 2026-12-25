"""Saving: read what changed, once, and send what the store does not have in packs."""

from __future__ import annotations

import errno
import os
import time
from collections import deque
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import msgspec

from . import packs
from .chunks import read_chunks
from .index import Index, keep_manifest, kept_manifest, one_at_a_time
from .remote import MissingChunksError, Remote
from .tree import Entry, Found, Manifest, Stamp, scan

TRIES = 4
BATCH = 4 << 20  # bytes of small files a reader takes at a time
MOST_IN_BATCH = 128
READERS = 1  # a second thread hands the interpreter lock around more than it reads

Chunks = list[tuple[bytes, bytes]]  # (id, contents)


class WorkspaceChangedError(RuntimeError):
    """Files kept changing while they were being saved."""


class _ChangedError(Exception):
    """A file changed between two reads of it."""


class Saved(msgspec.Struct):
    snapshot: str = ""
    files: int = 0
    read: int = 0
    """Files whose contents had to be read."""
    packs: int = 0
    sent: int = 0
    """Bytes uploaded, after compression."""
    seconds: dict[str, float] = {}


def _holds(entry: Entry) -> bool:
    """Whether the contents are this entry's to read: a further hard link has another's."""
    return entry.kind == "file" and not entry.target


def _read(base: bytes, file: Found) -> Iterator[tuple[bytes, bytes]]:
    """The chunks of one file, then a check that it did not change meanwhile."""
    path = os.path.join(base, file.entry.path)
    size = 0
    try:
        for chunk, offset, data in read_chunks(path):
            size = offset + len(data)
            if size > file.entry.size:  # it grew: do not read on into memory
                raise _ChangedError
            yield chunk, data
        if size != file.entry.size or Stamp.of(os.lstat(path)) != file.stamp:
            raise _ChangedError
    except OSError as e:
        if e.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
        raise _ChangedError from e


def _read_batch(base: bytes, batch: list[Found]) -> list[Chunks]:
    return [list(_read(base, file)) for file in batch]


def _batches(files: list[Found]) -> Iterator[list[Found]]:
    """Neighbouring files up to BATCH bytes. A larger file is a batch of its own."""
    batch: list[Found] = []
    size = 0
    for file in files:
        if batch and (size + file.entry.size > BATCH or len(batch) == MOST_IN_BATCH):
            yield batch
            batch, size = [], 0
        batch.append(file)
        size += file.entry.size
    if batch:
        yield batch


def _send(remote: Remote, group: Chunks) -> int:
    missing = remote.missing({chunk for chunk, _ in group})
    if not missing:
        return 0
    pack = packs.build((chunk, data) for chunk, data in group if chunk in missing)
    group.clear()  # the upload needs the packed bytes only, a third as many
    remote.upload(pack)
    return len(pack.body)


class _Packer:
    """Gathers new chunks in the order of the tree, so that files which are restored together lie
    together, and sends a pack's worth at a time. Only a few packs are on their way at once: memory
    does not grow with the workspace."""

    def __init__(
        self, remote: Remote, pool: ThreadPoolExecutor, most: int, held: set[bytes]
    ) -> None:
        self.remote, self.pool, self.most = remote, pool, most
        self.known = set(held)
        self.group: Chunks = []
        self.size = 0
        self.sending: deque[Future[int]] = deque()
        self.packs = self.sent = 0

    def add(self, chunk: bytes, data: bytes) -> None:
        if chunk in self.known:
            return
        self.known.add(chunk)
        if self.group and self.size + len(data) > packs.PACK:
            self._submit()
        self.group.append((chunk, data))
        self.size += len(data)

    def finish(self) -> None:
        if self.group:
            self._submit()
        while self.sending:
            self._wait()

    def _submit(self) -> None:
        while len(self.sending) >= self.most:
            self._wait()
        self.sending.append(self.pool.submit(_send, self.remote, self.group))
        self.group, self.size = [], 0

    def _wait(self) -> None:
        if sent := self.sending.popleft().result():
            self.packs += 1
            self.sent += sent


def _read_into(
    packer: _Packer,
    contents: dict[bytes, tuple[bytes, ...]],
    base: bytes,
    files: list[Found],
    pool: ThreadPoolExecutor,
    ahead: int,
) -> None:
    """Read `files`, note the chunks of each in `contents`, and hand them to `packer` in order."""
    waiting: deque[tuple[list[Found], Future[list[Chunks]] | None]] = deque()

    def take() -> None:
        batch, future = waiting.popleft()
        # A large file is read here, a chunk at a time, so that it is never held whole.
        results = future.result() if future else [_read(base, batch[0])]
        for file, chunks in zip(batch, results, strict=True):
            ids = []
            for chunk, data in chunks:
                ids.append(chunk)
                packer.add(chunk, data)
            contents[file.entry.path] = tuple(ids)

    for batch in _batches(files):
        large = batch[0].entry.size > BATCH
        waiting.append((batch, None if large else pool.submit(_read_batch, base, batch)))
        while len(waiting) > ahead:
            take()
    while waiting:
        take()


@one_at_a_time
def save(
    root: Path,
    remote: Remote,
    *,
    ignore: frozenset[bytes] = frozenset(),
    note: str = "",
    workers: int = 4,
) -> Saved:
    """Save the workspace below `root`. Only new contents are read and sent, by `workers` uploads at
    a time. Between two uploads each of them asks the service a few small things: with several, the
    link is not left idle meanwhile. Each holds a packed pack, and 16 MB more while packing it.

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

    with ThreadPoolExecutor(READERS) as readers, ThreadPoolExecutor(workers) as senders:
        for _ in range(TRIES):
            taken_ns = time.time_ns()
            found = scan(root, ignore)
            lap("scan")

            contents: dict[bytes, tuple[bytes, ...]] = {}
            changed: list[Found] = []
            for file in found:
                if _holds(file.entry):
                    known = index.chunks(file)
                    if known is None:
                        changed.append(file)
                    else:
                        contents[file.entry.path] = known
            # Every chunk the snapshot needs has to be kept from collection until the commit.
            # The parent's are kept by renewing it, which costs one small request.
            held = {c for _, chunks in index.files.values() for c in chunks}
            if held and not remote.renew(index.snapshot):
                held = {c for chunks in contents.values() for c in chunks}
                if held and remote.missing(held):
                    index = Index()  # the store lost chunks the index counts on: read everything
                    continue
            lap("ask")
            packer = _Packer(remote, senders, workers, held)
            report.read += len(changed)
            try:
                _read_into(packer, contents, base, changed, readers, 2 * workers)
                packer.finish()
            except _ChangedError:
                continue
            finally:
                report.packs += packer.packs
                report.sent += packer.sent
            lap("transfer")
            entries = tuple(
                msgspec.structs.replace(e, chunks=contents[e.target or e.path])
                if e.kind == "file"
                else e
                for e in (f.entry for f in found)
            )
            manifest = Manifest(entries).encode()
            previous = kept_manifest(root, parent) if parent else b""
            try:
                report.snapshot = remote.commit(manifest, parent, note, previous)
            except MissingChunksError:
                if not index.files:
                    raise
                index = Index()  # the store lost chunks the index counts on: read everything
                continue
            lap("commit")
            stamps = {f.entry.path: f.stamp for f in found}
            files = {p: (stamps[p], c) for p, c in contents.items()}
            Index(report.snapshot, taken_ns, files).store(root)
            keep_manifest(root, report.snapshot, manifest)
            report.files = sum(e.kind == "file" for e in entries)
            lap("index")
            return report
    raise WorkspaceChangedError(f"files in {root} changed during each of {TRIES} tries")
