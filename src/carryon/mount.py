"""A snapshot as a folder that is there at once: the contents of a file are fetched when it is
first read, the rest in the background. Linux, through FUSE.

The folder shows a tree in a cache directory, which has every file at its full size from the start.
A file whose contents are not all there says so in an extended attribute, which has one bit for each
chunk still missing. The attribute goes where the file goes: through renames, hard links, deletion
and a killed process. Reading through the folder fetches what is asked for first, so the zeros that
stand in for it in the cache are never seen.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from functools import wraps
from itertools import pairwise
from pathlib import Path
from typing import Any

import msgspec
from mfusepy import FUSE, FuseOSError, Operations

from . import packs
from .index import forget
from .remote import Place, Remote
from .restore import _remember
from .tree import Entry, Manifest

if sys.platform != "linux":  # the extended attributes and /proc it relies on
    raise ImportError("carryon mount needs Linux")

PENDING = "user.carryon.pending"
MTIME = "user.carryon.mtime"
"""The time of a file that chunks are being written into, which writing changes."""
MODE = "user.carryon.mode"
"""The mode of a file that may not be written. In the cache its owner may always write it, to fill
it in without changing the mode of a file for a moment, which a kill would make for good."""
ORDER = b".carryon-order"
"""The files of the last session, first opened first: the next mount fetches them first."""
READ_AHEAD = 1 << 20  # bytes of a pack fetched at once, as neighbouring files are read together
KEPT = 64 << 20  # bytes of fetched chunks kept in memory
FILLERS = 4  # threads that fetch what nobody has asked for
IDLE = 0.3  # seconds with nothing asked of the folder before they go on


class _Missing(msgspec.Struct, array_like=True):
    file: int  # which of the snapshot's files
    bits: bytes  # one for each chunk still to fetch, the first chunk the lowest


Frame = tuple[bytes, int, int]  # pack, start and length in it


class _Chunks:
    """Fetches chunks, a stretch of a pack at a time, and keeps the latest."""

    def __init__(self, remote: Remote, places: dict[bytes, Place]) -> None:
        self.remote, self.places = remote, places
        self.frames: dict[Frame, dict[bytes, Place]] = {}
        for chunk, place in places.items():
            self.frames.setdefault((place.pack, place.start, place.length), {})[chunk] = place
        self.next: dict[Frame, Frame] = {}  # the frame that follows one in its pack
        ordered = sorted(self.frames)
        for frame, after in pairwise(ordered):
            if frame[0] == after[0] and frame[1] + frame[2] == after[1]:
                self.next[frame] = after
        self.kept: OrderedDict[bytes, bytes] = OrderedDict()
        self.size = 0
        self.coming: dict[Frame, threading.Event] = {}
        self.lock = threading.Lock()

    def get(self, chunk: bytes) -> bytes:
        place = self.places[chunk]
        first = (place.pack, place.start, place.length)
        while True:
            with self.lock:
                if (data := self.kept.get(chunk)) is not None:
                    self.kept.move_to_end(chunk)
                    return data
                event = self.coming.get(first)
                if event is None:
                    stretch = [first]
                    end = first[1] + first[2]
                    while (after := self.next.get(stretch[-1])) and after not in self.coming:
                        if after[1] + after[2] - first[1] > READ_AHEAD:
                            break
                        stretch.append(after)
                        end = after[1] + after[2]
                    event = threading.Event()
                    self.coming.update(dict.fromkeys(stretch, event))
                    break
            event.wait()  # another thread is bringing it
        try:
            body = memoryview(self.remote.fetch(first[0], first[1], end - first[1]))
            found: dict[bytes, bytes] = {}
            for frame in stretch:
                at = frame[1] - first[1]
                part = self.remote.unseal(body[at : at + frame[2]])
                found.update(packs.unpack(part, self.frames[frame]))
            with self.lock:
                for other, data in found.items():
                    if other not in self.kept:
                        self.kept[other] = data
                        self.size += len(data)
                wanted = found[chunk]
                while self.size > KEPT and len(self.kept) > 1:
                    self.size -= len(self.kept.popitem(last=False)[1])
            return wanted
        finally:
            with self.lock:
                for frame in stretch:
                    self.coming.pop(frame, None)
            event.set()


class _Cache:
    """The tree in the cache directory, and filling in what its files still miss."""

    def __init__(self, tree: Path, files: list[Entry], chunks: _Chunks) -> None:
        self.base, self.files, self.chunks = os.fsencode(tree), files, chunks
        self.ctimes: dict[int, tuple[int, int]] = {}  # inode: its ctime here, and the one to show
        self.locks = [threading.Lock() for _ in range(64)]
        self.used = 0.0  # when the folder was last asked for something
        self.asked = 0  # reads that are waiting for the store
        self.counting = threading.Lock()

    def path(self, name: str) -> bytes:
        return os.path.join(self.base, os.fsencode(name.lstrip("/"))) if name != "/" else self.base

    def shown_ctime(self, info: os.stat_result) -> int:
        """Filling a file in changes its ctime, which the next save would take for a change. So
        the ctime it had before is shown as long as nothing else has touched it."""
        here = self.ctimes.get(info.st_ino)
        return here[1] if here and here[0] == info.st_ctime_ns else info.st_ctime_ns

    def lock_of(self, fd: int | bytes) -> threading.Lock:
        """One at a time changes what a file's attributes say of it."""
        info = os.fstat(fd) if isinstance(fd, int) else os.lstat(fd)
        return self.locks[info.st_ino % len(self.locks)]

    def seen(self, path: int | bytes, info: os.stat_result) -> tuple[int, int]:
        """The mode and time of a file as they are to be seen, which in the cache may differ."""
        mode, mtime_ns = info.st_mode, info.st_mtime_ns
        if stat.S_ISREG(mode):
            noted = os.listxattr(path)  # one call for the file that nothing is noted of
            if MODE in noted:
                mode = stat.S_IFREG | int(os.getxattr(path, MODE))
            if MTIME in noted:
                with contextlib.suppress(OSError):  # put back and removed in this moment
                    mtime_ns = int(os.getxattr(path, MTIME))
        return mode, mtime_ns

    def missing(self, fd: int | bytes) -> _Missing | None:
        try:
            raw = os.getxattr(fd, PENDING)
        except OSError as e:
            if e.errno in (errno.ENODATA, errno.EPERM):  # EPERM: not a regular file
                return None
            raise
        return msgspec.msgpack.decode(raw, type=_Missing)

    def bring(self, fd: int, start: int = 0, size: int | None = None) -> None:
        """Fetch what the bytes from `start` on, `size` of them or all, still miss."""
        state = self.missing(fd)
        if state is None:
            return
        entry = self.files[state.file]
        bits = int.from_bytes(state.bits, "little")
        end = entry.size if size is None else start + size
        wanted: list[tuple[int, int, bytes]] = []  # number, offset, data
        offset = 0
        for number, chunk in enumerate(entry.chunks):
            length = self.chunks.places[chunk].size
            if bits >> number & 1 and offset < end and offset + length > start:
                wanted.append((number, offset, self.chunks.get(chunk)))
            offset += length
        if wanted:
            self._write(fd, state.file, wanted)

    def _write(self, fd: int, file: int, wanted: list[tuple[int, int, bytes]]) -> None:
        inode = os.fstat(fd).st_ino
        with self.lock_of(fd):
            state = self.missing(fd)
            if state is None:
                return
            bits = int.from_bytes(state.bits, "little")
            before = os.fstat(fd)
            shown = self.shown_ctime(before)
            writable = os.open(f"/proc/self/fd/{fd}", os.O_WRONLY)
            try:
                # Writing changes the file's time. It is noted first, so that a process that is
                # killed half-way leaves a file that still shows its own.
                try:
                    kept = int(os.getxattr(writable, MTIME))
                except OSError:
                    kept = before.st_mtime_ns
                    os.setxattr(writable, MTIME, b"%d" % kept)
                for number, offset, data in wanted:
                    if bits >> number & 1:  # not filled in by another thread meanwhile
                        view = memoryview(data)
                        while view:
                            done = os.pwrite(writable, view, offset)
                            view, offset = view[done:], offset + done
                        bits &= ~(1 << number)
                os.utime(writable, ns=(before.st_atime_ns, kept))
                os.removexattr(writable, MTIME)
                # Only now that the contents are there does the file stop asking for them.
                if bits:
                    state = _Missing(file, bits.to_bytes(len(state.bits), "little"))
                    os.setxattr(writable, PENDING, msgspec.msgpack.encode(state))
                else:
                    os.removexattr(writable, PENDING)
            finally:
                os.close(writable)
            self.ctimes[inode] = os.fstat(fd).st_ctime_ns, shown

    def drop(self, fd: int) -> None:
        """The contents are about to be replaced: nothing is to be fetched for them any more."""
        with self.lock_of(fd):
            for name in (PENDING, MTIME):
                if name in os.listxattr(fd):
                    os.removexattr(fd, name)


def _errors[**P, R](work: Callable[P, R]) -> Callable[P, R]:
    """What goes wrong reaches the program that asked as an error, never as wrong contents."""

    @wraps(work)
    def reporting(*args: P.args, **more: P.kwargs) -> R:
        try:
            return work(*args, **more)
        except OSError as e:
            raise FuseOSError(e.errno or errno.EIO) from e
        except Exception as e:  # the store cannot be reached, or sent something else
            print(f"carryon mount: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            raise FuseOSError(errno.EIO) from e

    return reporting


class _Folder(Operations):  # type: ignore[misc]
    """The cache directory as FUSE shows it."""

    use_ns = True

    def __init__(self, cache: _Cache, ready: Callable[[], None]) -> None:
        self.cache, self.ready = cache, ready
        self.order: list[bytes] = []  # files in the order they were first opened
        self.seen: set[bytes] = set()

    def init(self, path: str) -> None:
        self.ready()

    @_errors
    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        self.cache.used = time.monotonic()
        at = fh if fh is not None else self.cache.path(path)
        info = os.fstat(at) if isinstance(at, int) else os.lstat(at)
        mode, mtime_ns = self.cache.seen(at, info)
        return {
            "st_mode": mode,
            "st_ino": info.st_ino,
            "st_nlink": info.st_nlink,
            "st_uid": info.st_uid,
            "st_gid": info.st_gid,
            "st_size": info.st_size,
            "st_blocks": (info.st_size + 511) // 512,  # of what is there once it is fetched
            "st_atime": info.st_atime_ns,
            "st_mtime": mtime_ns,
            "st_ctime": self.cache.shown_ctime(info),
        }

    @_errors
    def readdir(self, path: str, fh: int) -> list[str]:
        return [".", "..", *map(os.fsdecode, os.listdir(self.cache.path(path)))]

    @_errors
    def readlink(self, path: str) -> str:
        return os.fsdecode(os.readlink(self.cache.path(path)))

    @_errors
    def open(self, path: str, flags: int) -> int:
        self.cache.used = time.monotonic()
        real = self.cache.path(path)
        if real not in self.seen:
            self.seen.add(real)
            self.order.append(os.fsencode(path.lstrip("/")))
        writes = flags & os.O_ACCMODE != os.O_RDONLY
        # Writing may change part of a chunk, so all of the file has to be there first.
        if writes or flags & os.O_TRUNC:
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                if flags & os.O_TRUNC:
                    self.cache.drop(fd)
                else:
                    self.cache.bring(fd)
            finally:
                os.close(fd)
        # The kernel says where to write: appending here would ignore that.
        return os.open(real, flags & ~(os.O_APPEND | os.O_CREAT | os.O_EXCL) | os.O_NOFOLLOW)

    @_errors
    def create(self, path: str, mode: int, fi: Any = None) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        return os.open(self.cache.path(path), flags, mode)

    @_errors
    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        self.cache.used = time.monotonic()
        if self.cache.missing(fh) is not None:
            with self.cache.counting:
                self.cache.asked += 1
            try:
                self.cache.bring(fh, offset, size)
            finally:
                with self.cache.counting:
                    self.cache.asked -= 1
        return os.pread(fh, size, offset)

    @_errors
    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        return os.pwrite(fh, data, offset)

    @_errors
    def truncate(self, path: str, length: int, fh: int | None = None) -> None:
        real = self.cache.path(path)
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if length:
                self.cache.bring(fd)
            else:
                self.cache.drop(fd)
        finally:
            os.close(fd)
        os.truncate(real, length)

    @_errors
    def release(self, path: str, fh: int) -> None:
        os.close(fh)

    @_errors
    def flush(self, path: str, fh: int) -> None:
        os.close(os.dup(fh))

    @_errors
    def fsync(self, path: str, datasync: int, fh: int) -> None:
        os.fsync(fh)

    @_errors
    def mkdir(self, path: str, mode: int) -> None:
        os.mkdir(self.cache.path(path), mode)

    @_errors
    def rmdir(self, path: str) -> None:
        os.rmdir(self.cache.path(path))

    @_errors
    def unlink(self, path: str) -> None:
        os.unlink(self.cache.path(path))

    @_errors
    def rename(self, old: str, new: str) -> None:
        os.rename(self.cache.path(old), self.cache.path(new))

    @_errors
    def symlink(self, target: str, source: str) -> None:
        os.symlink(os.fsencode(source), self.cache.path(target))

    @_errors
    def link(self, target: str, source: str) -> None:
        os.link(self.cache.path(source), self.cache.path(target), follow_symlinks=False)

    @_errors
    def chmod(self, path: str, mode: int) -> None:
        real, mode = self.cache.path(path), stat.S_IMODE(mode)
        if not stat.S_ISREG(os.lstat(real).st_mode):
            os.chmod(real, mode)
            return
        os.chmod(real, mode | stat.S_IWUSR)
        if mode & stat.S_IWUSR:
            with contextlib.suppress(OSError):
                os.removexattr(real, MODE)
        else:
            os.setxattr(real, MODE, b"%d" % mode)

    @_errors
    def chown(self, path: str, uid: int, gid: int) -> None:
        os.chown(self.cache.path(path), uid, gid, follow_symlinks=False)

    @_errors
    def utimens(self, path: str, times: tuple[int, int] | None = None) -> None:
        now, real = time.time_ns(), self.cache.path(path)
        with self.cache.lock_of(real):  # not while a file's own time is being put back
            os.utime(real, ns=times or (now, now), follow_symlinks=False)

    @_errors
    def statfs(self, path: str) -> dict[str, int]:
        found = os.statvfs(self.cache.base)
        blocks = ("bsize", "frsize", "blocks", "bfree", "bavail")
        names = (*blocks, "files", "ffree", "favail", "namemax")
        return {f"f_{name}": getattr(found, f"f_{name}") for name in names}


class _Fuse(FUSE):  # type: ignore[misc]
    def rename_fuse_3(self, old: bytes, new: bytes, flags: int) -> int:
        if flags & ~1:  # swapping two names; "do not replace" the kernel has checked itself
            return -errno.EINVAL
        self.rename_fuse_2(old, new)
        return 0


def _build(tree: Path, manifest: Manifest, sizes: dict[bytes, int]) -> None:
    """The whole tree with nothing in its files yet."""
    base = os.fsencode(tree)
    os.mkdir(base, 0o700)
    number = 0
    for entry in manifest.entries:
        path = os.path.join(base, entry.path)
        if entry.kind == "folder":
            os.mkdir(path, 0o700)
        elif entry.kind == "link":
            os.symlink(entry.target, path)
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)
        elif entry.target:  # another name of an earlier file
            os.link(os.path.join(base, entry.target), path)
        else:
            if sum(sizes[c] for c in entry.chunks) != entry.size:
                raise packs.CorruptError(f"{os.fsdecode(entry.path)} has the wrong size")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.ftruncate(fd, entry.size)
                if entry.chunks:
                    every = (1 << len(entry.chunks)) - 1
                    bits = every.to_bytes((len(entry.chunks) + 7) // 8, "little")
                    os.setxattr(fd, PENDING, msgspec.msgpack.encode(_Missing(number, bits)))
                os.fchmod(fd, entry.mode | stat.S_IWUSR)
                if not entry.mode & stat.S_IWUSR:
                    os.setxattr(fd, MODE, b"%d" % entry.mode)
                os.utime(fd, ns=(entry.mtime_ns, entry.mtime_ns))
            finally:
                os.close(fd)
        number += entry.kind == "file" and not entry.target
    for entry in reversed(manifest.entries):
        if entry.kind == "folder":
            path = os.path.join(base, entry.path)
            os.chmod(path, entry.mode)
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns))


def _own_folder(cache: Path) -> None:
    """Make `cache`, or take one that no one else can have filled: the files in it are shown as
    the snapshot's, and by default it lies beside the folder, which may be a place that others
    write to."""
    cache.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        cache.mkdir(mode=0o700)
    found = os.lstat(cache)
    if (
        not stat.S_ISDIR(found.st_mode)
        or found.st_uid != os.getuid()
        or found.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise PermissionError(
            f"{cache} is not a folder of this user alone: move it away or give another --cache"
        )
    os.chmod(cache, 0o700)


def _prepare(cache: Path, remote: Remote, snapshot: str) -> tuple[Manifest, dict[bytes, Place]]:
    """The tree of `snapshot` in `cache`: made now, or left there by an earlier mount of it."""
    _own_folder(cache)
    tree, named = cache / "tree", cache / "snapshot"
    if tree.exists():
        if not named.exists() or named.read_text() != snapshot:
            raise FileExistsError(
                f"{cache} holds another snapshot, maybe with changes of its own: remove it or "
                "give another --cache"
            )
        raw = (cache / "manifest").read_bytes()
    else:
        raw = remote.manifest(snapshot)
    manifest = Manifest.decode(raw)
    if manifest.format != 1:
        raise packs.CorruptError("this snapshot is encrypted: a secret is needed")
    manifest.limit()
    places = remote.locate({chunk for file in manifest.files() for chunk in file.chunks})
    if not tree.exists():
        # Built under another name, so that a mount that is killed leaves no half of a tree.
        building = cache / f"tree.{os.getpid()}"
        _build(building, manifest, {chunk: place.size for chunk, place in places.items()})
        forget(building)
        _remember(building, snapshot, raw, manifest, frozenset())  # the next save reads no file
        (cache / "manifest").write_bytes(raw)
        named.write_text(snapshot)
        building.rename(tree)
    return manifest, places


class _Filler:
    """Fetches what nobody has asked for yet, the files of the last session first."""

    def __init__(self, cache: _Cache, folder: _Folder) -> None:
        self.cache, self.folder = cache, folder
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []

    def start(self, fill: bool) -> None:
        last = self._last_order()
        if fill:
            paths = self._paths(last)
            lock = threading.Lock()

            def work() -> None:
                while not self.stop.is_set():
                    with lock:
                        path = next(paths, None)
                    if path is None:
                        return
                    self._fill(path)

            self.threads += [threading.Thread(target=work, daemon=True) for _ in range(FILLERS)]
        self.threads.append(threading.Thread(target=self._note_order, args=(last,), daemon=True))
        for thread in self.threads:
            thread.start()

    def _paths(self, first: list[bytes]) -> Iterator[bytes]:
        yield from first
        for entry in self.cache.files:
            if not entry.target:
                yield entry.path

    def _fill(self, path: bytes) -> None:
        # Whoever is using the folder comes first: these threads and theirs share one interpreter.
        while self.cache.asked or time.monotonic() - self.cache.used < IDLE:
            if self.stop.wait(IDLE / 3):
                return
        try:
            fd = os.open(os.path.join(self.cache.base, path), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return  # gone, renamed or a link by now
        try:
            self.cache.bring(fd)
        except Exception as e:  # said once; a read of the file asks again
            print(f"carryon mount: fetching in the background: {e}", file=sys.stderr, flush=True)
            self.stop.set()
        finally:
            os.close(fd)

    def _last_order(self) -> list[bytes]:
        path = os.path.join(self.cache.base, ORDER)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return []
        try:
            self.cache.bring(fd)
            with open(fd, "rb", closefd=False) as file:
                names = file.read(8 << 20).split(b"\0")
        finally:
            os.close(fd)
        # Only paths of the snapshot: what the file says is not otherwise trusted.
        known = {entry.path for entry in self.cache.files}
        return [name for name in names if name in known]

    def _note_order(self, last: list[bytes]) -> None:
        written = last
        while True:
            stopping = self.stop.wait(2)
            opened = [p for p in self.folder.order.copy() if p != ORDER and b".carryon" not in p]
            # What this session has not opened yet keeps its place behind what it has.
            seen = set(opened)
            order = opened + [p for p in last if p not in seen]
            if opened and order != written:
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
                    fd = os.open(os.path.join(self.cache.base, ORDER), flags, 0o644)
                    try:
                        self.cache.drop(fd)
                        os.ftruncate(fd, 0)
                        os.write(fd, b"\0".join(order[:100_000]))
                    finally:
                        os.close(fd)
                    written = order
                except OSError:
                    pass
            if stopping:
                return


def mount(
    folder: Path,
    remote: Remote,
    snapshot: str,
    *,
    cache: Path | None = None,
    fill: bool = True,
    ready: Callable[[int, int], None] = lambda files, size: None,
) -> None:
    """Show `snapshot` at `folder` until it is unmounted (`fusermount3 -u`, or Ctrl-C here).

    `ready` is called with the number of files and their size once the folder is there. What is
    written stays in `cache`, by default beside the folder, and `save` saves it as usual.
    """
    folder = Path(os.path.realpath(folder))
    cache = cache or folder.parent / f".{folder.name}.carryon-mount"
    # A link in place of the cache is not followed: only the way to it is resolved.
    cache = Path(os.path.realpath(cache.parent)) / cache.name
    if cache.is_relative_to(folder) or folder.is_relative_to(cache):
        raise ValueError("the cache and the folder must lie apart")
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise FileExistsError(f"{folder} is not empty")
    manifest, places = _prepare(cache, remote, snapshot)
    files = [e for e in manifest.files() if not e.target]
    held = _Cache(cache / "tree", files, _Chunks(remote, places))

    def started() -> None:
        filler.start(fill)
        ready(len(files), manifest.size())

    shown = _Folder(held, started)
    filler = _Filler(held, shown)
    try:
        _Fuse(
            shown,
            str(folder),
            foreground=True,
            use_ino=True,  # the inodes of the cache, which the index of the folder names
            default_permissions=True,
            fsname="carryon",
        )
    finally:
        filler.stop.set()
        for thread in filler.threads:
            thread.join(5)
