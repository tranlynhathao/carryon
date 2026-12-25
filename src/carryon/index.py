"""What a workspace held when it was last saved, so that unchanged files need not be read."""

from __future__ import annotations

import errno
import fcntl
import os
import stat
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Concatenate, cast

import msgspec
import zstandard

from .chunks import Ids
from .packs import CorruptError, compress, decompress
from .tree import STATE, Found, Stamp

# A file written in the same tick of the clock as the scan can change again without a new time.
TICK = 20_000_000  # nanoseconds; the coarsest clock of common Linux kernels has 10 ms


class UnsafeStateError(OSError):
    """Something else is where carryon keeps a file or folder of its own."""


Known = tuple[Stamp, tuple[bytes, ...]]


class Record(msgspec.Struct, array_like=True):
    """What the index says of one file."""

    path: bytes
    stamp: Stamp
    chunks: tuple[bytes, ...]


class _Stored(msgspec.Struct):
    """The index as it is on disk: its files in path order, the order the folder is walked in."""

    snapshot: str = ""
    taken_ns: int = 0
    records: list[msgspec.Raw] = []


class Index(msgspec.Struct):
    snapshot: str = ""
    taken_ns: int = 0
    files: dict[bytes, Known] = {}

    def chunks(self, found: Found) -> tuple[bytes, ...] | None:
        """The chunks of a file that has not changed since; None when it has to be read."""
        return _unchanged(self.files.get(found.entry.path), found.stamp, self.taken_ns)

    @staticmethod
    def load(root: Path) -> Index:
        stored = _load(root)
        decode = msgspec.msgpack.Decoder(Record).decode
        records = map(decode, stored.records)
        return Index(
            stored.snapshot, stored.taken_ns, {r.path: (r.stamp, r.chunks) for r in records}
        )

    def store(self, root: Path) -> None:
        records = bytearray()
        encoder = msgspec.msgpack.Encoder()
        for path, (stamp, chunks) in sorted(self.files.items()):
            encoder.encode_into(Record(path, stamp, chunks), records, -1)
        store_encoded(root, self.snapshot, self.taken_ns, len(self.files), records)


def _unchanged(known: Known | None, stamp: Stamp, taken_ns: int) -> tuple[bytes, ...] | None:
    if known is None or known[0] != stamp:
        return None
    newest = max(stamp.mtime_ns, stamp.ctime_ns)
    return known[1] if newest < taken_ns - TICK else None


class _Path(msgspec.Struct, array_like=True):
    path: bytes  # of a record: what follows it is skipped


class LastSave:
    """An `Index` as a save reads it: one file at a time, in the order the folder is walked, as all
    of them at once take several times the memory."""

    def __init__(self, stored: _Stored | None = None) -> None:
        stored = stored or _Stored()
        self.snapshot, self.taken_ns, self.records = (
            stored.snapshot,
            stored.taken_ns,
            stored.records,
        )
        self._at, self._next = 0, b""
        self._path = msgspec.msgpack.Decoder(_Path).decode
        self._record = msgspec.msgpack.Decoder(Record).decode

    def chunks(self, found: Found) -> tuple[bytes, ...] | None:
        """The chunks of a file that has not changed since; None when it has to be read. Files are
        asked for in path order: one that is not there any more is passed over."""
        path = found.entry.path
        while self._at < len(self.records):
            self._next = self._next or self._path(self.records[self._at]).path
            if self._next > path:
                break
            at, self._at, self._next = self._at, self._at + 1, b""
            record = self._record(self.records[at])
            if record.path == path:
                return _unchanged((record.stamp, record.chunks), found.stamp, self.taken_ns)
        return None

    def every_chunk[T: Ids](self, into: T) -> T:
        """`into` with the chunks of all its files."""
        for raw in self.records:
            for chunk in self._record(raw).chunks:
                into.add(chunk)
        return into

    @staticmethod
    def load(root: Path) -> LastSave:
        return LastSave(_load(root))


def _load(root: Path) -> _Stored:
    try:
        return msgspec.msgpack.decode(_path(root).read_bytes(), type=_Stored)
    except (FileNotFoundError, msgspec.DecodeError):
        return _Stored()


class _Encoded(msgspec.Struct):
    """`_Stored` with its records encoded already."""

    snapshot: str
    taken_ns: int
    records: msgspec.Raw


def store_encoded(
    root: Path, snapshot: str, taken_ns: int, count: int, records: bytes | bytearray
) -> None:
    """Keep an index of `count` records, which are encoded one after the other."""
    listed = b"\xdd" + count.to_bytes(4, "big") + records  # a msgpack array of them
    _write(
        _path(root),
        msgspec.msgpack.encode(_Encoded(snapshot, taken_ns, msgspec.Raw(listed))),
    )


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(exist_ok=True)
    fresh = path.with_suffix(".new")
    fresh.write_bytes(data)
    fresh.replace(path)


def _path(root: Path) -> Path:
    folder = root / os.fsdecode(STATE)
    if folder.is_symlink():  # the workspace is untrusted: nothing is written through its links
        raise UnsafeStateError(f"{folder} is a link: remove it")
    return folder / "index"


def keep_manifest(root: Path, snapshot: str, manifest: bytes) -> None:
    """Keep the manifest of the snapshot the folder is at: the next one is sent as a difference."""
    _write(
        _path(root).with_name("manifest"), msgspec.msgpack.encode((snapshot, compress(manifest)))
    )


def kept_manifest(root: Path, snapshot: str) -> bytes:
    """The manifest of `snapshot` if it is the one kept, else nothing."""
    try:
        kept = _path(root).with_name("manifest").read_bytes()
        name, packed = msgspec.msgpack.decode(kept, type=tuple[str, bytes])
        return decompress(packed, 1 << 30) if name == snapshot else b""
    except (FileNotFoundError, msgspec.DecodeError, CorruptError, zstandard.ZstdError):
        return b""


def forget(root: Path) -> None:
    _path(root).unlink(missing_ok=True)


def _open_lock(root: Path) -> int:
    """The lock of a folder: beside it, because a restore replaces the folder itself."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    beside = root.parent / f".{root.name}.carryon-lock"
    try:
        try:
            fd = os.open(beside, flags, 0o600)
        except PermissionError:
            if os.path.lexists(beside):
                raise UnsafeStateError(f"{beside} belongs to someone else") from None
            folder = _path(root).parent  # nothing may be made beside: no restore can swap either
            folder.mkdir(exist_ok=True)
            at = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open("lock", flags, 0o600, dir_fd=at)
            finally:
                os.close(at)
    except OSError as e:
        if e.errno != errno.ELOOP:
            raise
        raise UnsafeStateError(f"the lock of {root} is a link: remove it") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise UnsafeStateError(f"the lock of {root} is not a file of this user")
    return fd


def one_at_a_time[**P, R](
    work: Callable[Concatenate[Path, P], R],
) -> Callable[Concatenate[Path, P], R]:
    """Let one save or restore of a folder run at a time, also across processes."""

    @wraps(work)
    def locked(root: Path, *args: P.args, **more: P.kwargs) -> R:
        real = Path(os.path.realpath(root))
        real.parent.mkdir(parents=True, exist_ok=True)
        fd = _open_lock(real)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return work(root, *args, **more)
        finally:
            os.close(fd)

    return cast("Callable[Concatenate[Path, P], R]", locked)
