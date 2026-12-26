"""Saving: read what changed, once, and send what the store does not have in packs."""

from __future__ import annotations

import errno
import os
import threading
import time
from array import array
from collections import deque
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import msgspec

from . import chunks as cutting
from . import packs
from .chunks import Chunks, Ids, no_ids, read_chunks
from .index import LastSave, keep_manifest, kept_manifest, one_at_a_time, store_encoded
from .remote import MissingChunksError, Remote
from .tree import END, Entry, Found, Stamp, header, walk

TRIES = 4
BATCH = 4 << 20  # bytes of small files a reader takes at a time
MOST_IN_BATCH = 128
READERS = 1  # a second thread hands the interpreter lock around more than it reads
AHEAD = 2  # batches read before they are wanted
# Bytes of packs on their way, packed or not. A later save holds the last index and two manifests
# besides, and has less to send.
FIRST_BUDGET, LATER_BUDGET = 64 << 20, 32 << 20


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


class _Tree:
    """The manifest and the index of what is being saved, encoded as the folder is walked: as
    objects the entries of a large tree take several times the memory. A file whose contents have
    to be read leaves its chunks out of both, to be filled in once they are known."""

    def __init__(self) -> None:
        self.entries = self.files = self.records = self.read = 0
        self.manifest, self.index = bytearray(), bytearray()
        self.contents: dict[bytes, tuple[bytes, ...]] = {}  # of files read, or with other names
        # Three numbers for each: the start and end of an entry in the manifest, and where its
        # chunks belong in the index.
        self.gaps = array("Q")
        self._encoder = msgspec.msgpack.Encoder()

    def walked(self, found: Iterable[Found], last: LastSave) -> Iterator[Found]:
        """Take in all of `found`, and give those that have to be read."""
        for file in found:
            entry = file.entry
            self.entries += 1
            self.files += entry.kind == "file"
            holds = entry.kind == "file" and not entry.target  # a further hard link has another's
            known = last.chunks(file) if holds else None
            if known is not None:
                entry = msgspec.structs.replace(entry, chunks=known)
                self._record(file)
                self._encoder.encode_into(known, self.index, -1)
                if file.linked:
                    self.contents[entry.path] = known
            start = len(self.manifest)
            self._encoder.encode_into(entry, self.manifest, -1)
            if entry.kind != "file" or known is not None:
                continue
            if holds:
                self._record(file)
                self.read += 1
            self.gaps.extend((start, len(self.manifest), len(self.index)))
            if holds:
                yield file

    def _record(self, file: Found) -> None:
        """An index record up to its chunks, which come next."""
        self.records += 1
        self.index.append(0x93)  # an array of three: path, stamp, chunks
        self._encoder.encode_into(file.entry.path, self.index, -1)
        self._encoder.encode_into(file.stamp, self.index, -1)

    def fill(self) -> bytes:
        """The manifest, now that every file has been read; `index` is complete after it."""
        if not self.gaps:  # nothing was read: copy the manifest once, not twice
            unchanged = b"".join((header(self.entries), self.manifest, bytes((END,))))
            self.manifest, self.contents = bytearray(), {}
            return unchanged
        decode = msgspec.msgpack.Decoder(Entry).decode
        manifest, index = header(self.entries), bytearray()
        old_manifest, old_index = memoryview(self.manifest), memoryview(self.index)
        done = noted = 0
        for at in range(0, len(self.gaps), 3):
            start, end, hole = self.gaps[at : at + 3]
            entry = decode(old_manifest[start:end])
            found = self.contents[entry.target or entry.path]
            manifest += old_manifest[done:start]
            self._encoder.encode_into(msgspec.structs.replace(entry, chunks=found), manifest, -1)
            done = end
            if not entry.target:
                index += old_index[noted:hole]
                self._encoder.encode_into(found, index, -1)
                noted = hole
        manifest += old_manifest[done:]
        manifest.append(END)
        index += old_index[noted:]
        old_manifest.release()
        old_index.release()
        self.manifest, self.index, self.contents = bytearray(), index, {}
        return bytes(manifest)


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
    """The chunks of each of these small files."""
    if not cutting.NATIVE_READS:
        return [list(_read(base, file)) for file in batch]
    stamps = [(s.size, s.mtime_ns, s.ctime_ns, s.inode) for s in (f.stamp for f in batch)]
    paths = [os.path.join(base, file.entry.path) for file in batch]
    read = cutting.read_small(paths, stamps)
    found = [file for file in read if file is not None]
    if len(found) < len(read):
        raise _ChangedError
    return found


def _batches(files: Iterable[Found]) -> Iterator[list[Found]]:
    """Neighbouring files up to BATCH bytes."""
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


class _Group:
    """The new chunks that will make one pack, end to end in one buffer: memory in a few large
    pieces goes back to the system when freed, in many small ones it often does not."""

    __slots__ = ("data", "parts")

    def __init__(self) -> None:
        self.data = bytearray()
        self.parts: list[tuple[bytes, int, int]] = []  # the id, start and size of each chunk


class _Uploads:
    """Packs on their way: at most `most` of them, and `budget` bytes of them, so that memory does
    not grow with the workspace."""

    def __init__(self, remote: Remote, pool: ThreadPoolExecutor, most: int, budget: int) -> None:
        self.remote, self.pool, self.most, self.budget = remote, pool, most, budget
        self.sending: deque[Future[int]] = deque()
        self.packs = self.sent = 0
        self.bytes = 0
        self.room = threading.Condition()

    def send(self, group: _Group) -> None:
        while len(self.sending) >= self.most:
            self._wait()
        size = len(group.data)
        with self.room:
            self.room.wait_for(lambda: not self.bytes or self.bytes + size <= self.budget)
            self.bytes += size
        self.sending.append(self.pool.submit(self._send, group))

    def starved(self) -> bool:
        """Whether the link is about to run out of packs: two on their way are not enough, as
        each is first asked about and packed."""
        while self.sending and self.sending[0].done():
            self._wait()
        return sum(not f.done() for f in self.sending) < 3

    def finish(self) -> None:
        while self.sending:
            self._wait()

    def _send(self, group: _Group) -> int:
        holding = len(group.data)
        try:
            missing = self.remote.missing({chunk for chunk, _, _ in group.parts})
            if not missing:
                return 0
            view = memoryview(group.data)
            pack = packs.build(
                (chunk, view[at : at + size]) for chunk, at, size in group.parts if chunk in missing
            )
            del view
            group.data = bytearray()  # the upload needs the packed bytes only
            self._free(holding - len(pack.body))
            holding = len(pack.body)
            self.remote.upload(pack)
            return holding
        finally:
            self._free(holding)

    def _free(self, size: int) -> None:
        with self.room:
            self.bytes -= size
            self.room.notify_all()

    def _wait(self) -> None:
        if sent := self.sending.popleft().result():
            self.packs += 1
            self.sent += sent


class _Packer:
    """Gathers new chunks in the order they come, so that files which are restored together lie
    together, and hands them on a pack's worth at a time."""

    def __init__(self, uploads: _Uploads, known: Ids) -> None:
        self.uploads, self.known = uploads, known
        self.group = _Group()

    def add(self, chunk: bytes, data: bytes | memoryview) -> bool:
        """Take a chunk that is not known yet. True if a pack went off to make room for it."""
        if chunk in self.known:
            return False
        self.known.add(chunk)
        full = bool(self.group.parts) and len(self.group.data) + len(data) > packs.PACK
        if full:
            self.flush()
        self.group.parts.append((chunk, len(self.group.data), len(data)))
        self.group.data += data
        return full

    def flush(self) -> None:
        if self.group.parts:
            self.uploads.send(self.group)
            self.group = _Group()


def _noting(
    contents: dict[bytes, tuple[bytes, ...]], base: bytes, file: Found
) -> Iterator[tuple[bytes, bytes]]:
    """The chunks of one file, which is noted in `contents` once it has been read."""
    ids = []
    for chunk, data in _read(base, file):
        ids.append(chunk)
        yield chunk, data
    contents[file.entry.path] = tuple(ids)


def _read_into(
    uploads: _Uploads,
    known: Ids,
    contents: dict[bytes, tuple[bytes, ...]],
    base: bytes,
    files: Iterable[Found],
    pool: ThreadPoolExecutor,
) -> None:
    """Read `files`, note the chunks of each in `contents`, and send those not in `known`.

    Small files cost the processor much and the link little, as source code compresses well; large
    ones, such as the packs of a .git folder, the other way round. Sent one kind after the other,
    the link stands idle while the small files are read. So the large ones have packs of their own
    and fill in whenever the uploads run short.
    """
    small, large = _Packer(uploads, known), _Packer(uploads, known)
    later: deque[Found] = deque()  # large files that were found and not yet read
    reading: Iterator[tuple[bytes, bytes]] | None = None
    waiting: deque[tuple[list[Found], Future[list[Chunks]]]] = deque()

    def fill() -> None:
        """Read large files, a chunk at a time, until a pack of them has gone off."""
        nonlocal reading
        while reading or later:
            reading = reading or _noting(contents, base, later.popleft())
            for chunk, data in reading:
                if large.add(chunk, data):
                    return
            reading = None

    def small_ones() -> Iterator[Found]:
        for file in files:
            if file.entry.size > BATCH:
                later.append(file)
            else:
                yield file

    def take() -> None:
        if uploads.starved():
            fill()
        batch, future = waiting.popleft()
        for file, parts in zip(batch, future.result(), strict=True):
            ids = []
            for chunk, data in parts:
                ids.append(chunk)
                small.add(chunk, data)
            contents[file.entry.path] = tuple(ids)

    for batch in _batches(small_ones()):
        waiting.append((batch, pool.submit(_read_batch, base, batch)))
        while len(waiting) > AHEAD:
            take()
    while waiting:
        take()
    while reading or later:
        fill()
    small.flush()
    large.flush()


@one_at_a_time
def save(
    root: Path,
    remote: Remote,
    *,
    ignore: frozenset[bytes] = frozenset(),
    note: str = "",
    workers: int = 8,
) -> Saved:
    """Save the workspace below `root`. Only new contents are read and sent, by `workers` uploads at
    a time. Between two uploads each of them asks the service a few small things: with several, the
    link is not left idle meanwhile. Each holds a packed pack, and 16 MB more while packing it.

    The snapshot follows the one the folder was last saved as or restored from. When nothing has
    changed since, that one is returned and `note` is dropped.
    """
    base = os.fsencode(root)
    report = Saved()
    clock = time.perf_counter()
    lost = False  # whether the store no longer has what the last save counts on

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        report.seconds[name] = report.seconds.get(name, 0) + now - clock
        clock = now

    with ThreadPoolExecutor(READERS) as readers, ThreadPoolExecutor(workers) as senders:
        for _ in range(TRIES):
            last = LastSave.load(root)
            parent = last.snapshot
            if lost:
                last = LastSave()
            followed = bool(last.records)
            # Every chunk the snapshot needs has to be kept from collection until the commit.
            # The parent's are kept by renewing it, which costs one small request.
            held = last.every_chunk(no_ids())
            if len(held) and not remote.renew(parent):
                every = last.every_chunk(set[bytes]())
                held = every - remote.missing(every)
            lap("ask")

            taken_ns = time.time_ns()
            tree = _Tree()

            budget = LATER_BUDGET if followed else FIRST_BUDGET
            uploads = _Uploads(remote, senders, workers, budget)
            try:
                changed = tree.walked(walk(root, ignore), last)
                _read_into(uploads, held, tree.contents, base, changed, readers)
                report.files, report.read = tree.files, report.read + tree.read
                del held, last
                # The manifest is made while the last packs are on their way.
                manifest = tree.fill()
                previous = kept_manifest(root, parent) if parent else b""
                if previous == manifest:
                    previous = manifest  # one of the two is enough
                uploads.finish()
            except _ChangedError:
                continue
            finally:
                report.packs += uploads.packs
                report.sent += uploads.sent
            lap("transfer")

            try:
                report.snapshot = remote.commit(manifest, parent, note, previous)
            except MissingChunksError:
                if not followed:
                    raise
                lost = True  # the store lost chunks the index counts on: read everything
                continue
            del previous
            lap("commit")
            store_encoded(root, report.snapshot, taken_ns, tree.records, tree.index)
            keep_manifest(root, report.snapshot, manifest)
            lap("index")
            return report
    raise WorkspaceChangedError(f"files in {root} changed during each of {TRIES} tries")
