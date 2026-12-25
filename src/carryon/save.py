"""Saving: read what changed, once, and send what the store does not have in packs."""

from __future__ import annotations

import errno
import os
import threading
import time
from collections import deque
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import msgspec

from . import packs
from .chunks import read_chunks
from .index import LastSave, keep_manifest, kept_manifest, one_at_a_time, store_encoded
from .remote import MissingChunksError, Remote
from .tree import Entry, Found, Stamp, encode, walk

TRIES = 4
BATCH = 4 << 20  # bytes of small files a reader takes at a time
MOST_IN_BATCH = 128
READERS = 1  # a second thread hands the interpreter lock around more than it reads
AHEAD = 2  # batches read before they are wanted
BUDGET = 48 << 20  # bytes of packs on their way, packed or not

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


def _whole(entry: Entry, contents: dict[bytes, tuple[bytes, ...]]) -> Entry:
    """The entry of a file with its chunks, which a further hard link takes from the first."""
    if entry.kind != "file":
        return entry
    return msgspec.structs.replace(entry, chunks=contents[entry.target or entry.path])


def _encode_tree(
    records: list[bytes],
    stamps: dict[bytes, bytes],
    contents: dict[bytes, tuple[bytes, ...]],
    known_files: bytearray,
) -> tuple[bytes, int]:
    """The manifest and the number of its files. What the next index says of each file is added to
    `known_files` in the same pass."""
    encoder, decode = msgspec.msgpack.Encoder(), msgspec.msgpack.Decoder(Entry).decode
    files = 0

    def entries() -> Iterator[Entry]:
        nonlocal files
        for record in records:
            entry = decode(record)
            files += entry.kind == "file"
            if _holds(entry):
                encoder.encode_into(entry.path, known_files, -1)
                said = (msgspec.Raw(stamps[entry.path]), contents[entry.path])
                encoder.encode_into(said, known_files, -1)
            yield _whole(entry, contents)

    manifest = encode(entries(), len(records))
    return manifest, files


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
    """Packs on their way: at most `most` of them, and `BUDGET` bytes of them, so that memory does
    not grow with the workspace."""

    def __init__(self, remote: Remote, pool: ThreadPoolExecutor, most: int) -> None:
        self.remote, self.pool, self.most = remote, pool, most
        self.sending: deque[Future[int]] = deque()
        self.packs = self.sent = 0
        self.bytes = 0
        self.room = threading.Condition()

    def send(self, group: _Group) -> None:
        while len(self.sending) >= self.most:
            self._wait()
        size = len(group.data)
        with self.room:
            self.room.wait_for(lambda: not self.bytes or self.bytes + size <= BUDGET)
            self.bytes += size
        self.sending.append(self.pool.submit(self._send, group))

    def starved(self) -> bool:
        """Whether the pool has less to do than it can."""
        while self.sending and self.sending[0].done():
            self._wait()
        return sum(not f.done() for f in self.sending) < self.most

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

    def __init__(self, uploads: _Uploads, known: set[bytes]) -> None:
        self.uploads, self.known = uploads, known
        self.group = _Group()

    def add(self, chunk: bytes, data: bytes) -> bool:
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


def _one_by_one(
    contents: dict[bytes, tuple[bytes, ...]], base: bytes, files: list[Found]
) -> Iterator[tuple[bytes, bytes]]:
    """The chunks of `files`, each file noted in `contents` once it has been read."""
    for file in files:
        ids = []
        for chunk, data in _read(base, file):
            ids.append(chunk)
            yield chunk, data
        contents[file.entry.path] = tuple(ids)


def _read_into(
    uploads: _Uploads,
    known: set[bytes],
    contents: dict[bytes, tuple[bytes, ...]],
    base: bytes,
    files: list[Found],
    pool: ThreadPoolExecutor,
) -> None:
    """Read `files`, note the chunks of each in `contents`, and send those not in `known`.

    Small files cost the processor much and the link little, as source code compresses well; large
    ones, such as the packs of a .git folder, the other way round. Sent one kind after the other,
    the link stands idle while the small files are read. So the large ones have packs of their own
    and fill in whenever the uploads run short.
    """
    small, large = _Packer(uploads, known), _Packer(uploads, known)
    big = _one_by_one(contents, base, [f for f in files if f.entry.size > BATCH])
    waiting: deque[tuple[list[Found], Future[list[Chunks]]]] = deque()

    def take() -> None:
        if uploads.starved():
            for chunk, data in big:  # a large file is never held whole
                if large.add(chunk, data):
                    break
        batch, future = waiting.popleft()
        for file, chunks in zip(batch, future.result(), strict=True):
            ids = []
            for chunk, data in chunks:
                ids.append(chunk)
                small.add(chunk, data)
            contents[file.entry.path] = tuple(ids)

    for batch in _batches([f for f in files if f.entry.size <= BATCH]):
        waiting.append((batch, pool.submit(_read_batch, base, batch)))
        while len(waiting) > AHEAD:
            take()
    while waiting:
        take()
    for chunk, data in big:
        large.add(chunk, data)
    small.flush()
    large.flush()
    uploads.finish()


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
    report = Saved()
    encoder = msgspec.msgpack.Encoder()
    clock = time.perf_counter()
    lost = False  # whether the store no longer has what the last save counts on

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        report.seconds[name] = report.seconds.get(name, 0) + now - clock
        clock = now

    with ThreadPoolExecutor(READERS) as readers, ThreadPoolExecutor(workers) as senders:
        for _ in range(TRIES):
            index = LastSave() if lost else LastSave.load(root)
            parent = LastSave.load(root).snapshot if lost else index.snapshot
            taken_ns = time.time_ns()
            # The tree is kept encoded: as objects it takes several times the memory.
            records: list[bytes] = []
            stamps: dict[bytes, bytes] = {}
            contents: dict[bytes, tuple[bytes, ...]] = {}
            changed: list[Found] = []
            for file in walk(root, ignore):
                records.append(encoder.encode(file.entry))
                if _holds(file.entry):
                    stamps[file.entry.path] = encoder.encode(file.stamp)
                    known = index.chunks(file)
                    if known is None:
                        changed.append(file)
                    else:
                        contents[file.entry.path] = known
            lap("scan")
            # Every chunk the snapshot needs has to be kept from collection until the commit.
            # The parent's are kept by renewing it, which costs one small request.
            followed = bool(index.files)
            held = index.every_chunk(contents)
            if held and not remote.renew(index.snapshot):
                held = {c for chunks in contents.values() for c in chunks}
                if held and remote.missing(held):
                    lost = True  # the store lost chunks the index counts on: read everything
                    continue
            del index
            lap("ask")
            uploads = _Uploads(remote, senders, workers)
            report.read += len(changed)
            try:
                _read_into(uploads, held, contents, base, changed, readers)
            except _ChangedError:
                continue
            finally:
                report.packs += uploads.packs
                report.sent += uploads.sent
            del held, changed
            lap("transfer")

            # The manifest and the next index, from one pass over the tree.
            known_files = bytearray(b"\xdf" + len(contents).to_bytes(4, "big"))  # a map32

            manifest, report.files = _encode_tree(records, stamps, contents, known_files)
            del records, stamps, contents
            previous = kept_manifest(root, parent) if parent else b""
            try:
                report.snapshot = remote.commit(manifest, parent, note, previous)
            except MissingChunksError:
                if not followed:
                    raise
                lost = True
                continue
            del previous
            lap("commit")
            store_encoded(root, report.snapshot, taken_ns, known_files)
            keep_manifest(root, report.snapshot, manifest)
            lap("index")
            return report
    raise WorkspaceChangedError(f"files in {root} changed during each of {TRIES} tries")
