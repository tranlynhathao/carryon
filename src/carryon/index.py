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

from .packs import CorruptError, compress, decompress
from .tree import STATE, Found, Stamp

# A file written in the same tick of the clock as the scan can change again without a new time.
TICK = 20_000_000  # nanoseconds; the coarsest clock of common Linux kernels has 10 ms


class UnsafeStateError(OSError):
    """Something else is where carryon keeps a file or folder of its own."""


class Index(msgspec.Struct):
    snapshot: str = ""
    taken_ns: int = 0
    files: dict[bytes, tuple[Stamp, tuple[bytes, ...]]] = {}

    def chunks(self, found: Found) -> tuple[bytes, ...] | None:
        """The chunks of a file that has not changed since; None when it has to be read."""
        return _unchanged(self.files.get(found.entry.path), found.stamp, self.taken_ns)

    @staticmethod
    def load(root: Path) -> Index:
        try:
            return msgspec.msgpack.decode(_path(root).read_bytes(), type=Index)
        except (FileNotFoundError, msgspec.DecodeError):
            return Index()

    def store(self, root: Path) -> None:
        _write(_path(root), msgspec.msgpack.encode(self))


Known = tuple[Stamp, tuple[bytes, ...]]


def _unchanged(known: Known | None, stamp: Stamp, taken_ns: int) -> tuple[bytes, ...] | None:
    if known is None or known[0] != stamp:
        return None
    newest = max(stamp.mtime_ns, stamp.ctime_ns)
    return known[1] if newest < taken_ns - TICK else None


class LastSave(msgspec.Struct):
    """An `Index` as a save reads it: what it says of a file is decoded when asked for, as all of
    it at once takes several times the memory."""

    snapshot: str = ""
    taken_ns: int = 0
    files: dict[bytes, msgspec.Raw] = {}

    def chunks(self, found: Found) -> tuple[bytes, ...] | None:
        raw = self.files.get(found.entry.path)
        known = None if raw is None else msgspec.msgpack.decode(raw, type=Known)
        return _unchanged(known, found.stamp, self.taken_ns)

    def every_chunk(self, known: dict[bytes, tuple[bytes, ...]]) -> set[bytes]:
        """The chunks of all its files. `known` holds those of the unchanged ones already."""
        held = {c for chunks in known.values() for c in chunks}
        for path, raw in self.files.items():
            if path not in known:
                held.update(msgspec.msgpack.decode(raw, type=Known)[1])
        return held

    @staticmethod
    def load(root: Path) -> LastSave:
        try:
            return msgspec.msgpack.decode(_path(root).read_bytes(), type=LastSave)
        except (FileNotFoundError, msgspec.DecodeError):
            return LastSave()


class _Encoded(msgspec.Struct):
    """An `Index` with its files encoded already."""

    snapshot: str
    taken_ns: int
    files: msgspec.Raw


def store_encoded(root: Path, snapshot: str, taken_ns: int, files: bytes | bytearray) -> None:
    kept = _Encoded(snapshot, taken_ns, msgspec.Raw(files))
    _write(_path(root), msgspec.msgpack.encode(kept))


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
