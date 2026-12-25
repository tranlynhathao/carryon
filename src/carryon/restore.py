"""Restoring: make a folder equal to a snapshot, fetching only what it does not hold already."""

from __future__ import annotations

import ctypes
import os
import shutil
import stat
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import msgspec

from . import packs
from .chunks import read_chunks
from .index import TICK, Index, forget, keep_manifest, kept_manifest, one_at_a_time
from .remote import Place, Remote
from .tree import MOST_BYTES, MOST_ENTRIES, Entry, Found, Manifest, Stamp, scan

GAP = 64 << 10  # unwanted bytes worth reading over to save a request
RANGE = 8 << 20  # the most one request asks for
ZEROS = bytes(64 << 10)
# Threads that write files at once. Each system call gives up and takes back the interpreter lock,
# and with more threads they spend longer handing it over than writing.
WRITERS = 2

try:
    import carryon_native

    native = carryon_native if hasattr(carryon_native, "link_files") else None
except ImportError:
    native = None

THREADS = min(os.cpu_count() or 1, 8)


class NotEmptyError(FileExistsError):
    """The folder holds something that restoring would delete."""


class SwapError(OSError):
    """The folder cannot be replaced with one rename."""


class Restored(msgspec.Struct):
    files: int = 0
    written: int = 0
    """Files whose contents were fetched."""
    requests: int = 0
    fetched: int = 0
    seconds: dict[str, float] = {}


class _Range(msgspec.Struct):
    """Neighbouring frames of one pack, read with one request."""

    pack: bytes
    start: int
    end: int
    frames: dict[tuple[int, int], dict[bytes, Place]]


def _ranges(places: dict[bytes, Place]) -> Iterator[_Range]:
    frames: dict[bytes, dict[tuple[int, int], dict[bytes, Place]]] = defaultdict(dict)
    for chunk, place in places.items():
        frames[place.pack].setdefault((place.start, place.length), {})[chunk] = place
    for pack, of_pack in frames.items():
        current: _Range | None = None
        for (start, length), chunks in sorted(of_pack.items(), key=lambda item: item[0]):
            end = start + length
            if current and start - current.end <= GAP and end - current.start <= RANGE:
                current.end = end
                current.frames[start, length] = chunks
            else:
                if current:
                    yield current
                current = _Range(pack, start, end, {(start, length): chunks})
        if current:
            yield current


class _Writer:
    """Creates files from chunks that arrive in any order, from several threads."""

    def __init__(self, base: bytes, files: Iterable[Entry], sizes: dict[bytes, int]) -> None:
        self.base = base
        self.uses: dict[bytes, list[tuple[Entry, int]]] = defaultdict(list)
        self.left: dict[bytes, int] = {}
        self.lock = threading.Lock()
        for file in files:
            offset = 0
            for chunk in file.chunks:
                self.uses[chunk].append((file, offset))
                offset += sizes[chunk]
            if offset != file.size:
                raise packs.CorruptError(f"{os.fsdecode(file.path)} has the wrong size")
            self.left[file.path] = len(file.chunks)
            if len(file.chunks) != 1:
                self._create(file, b"", done=not file.chunks)

    def _create(self, file: Entry, data: bytes, *, done: bool) -> None:
        # Exclusive, so that a link someone put there meanwhile is not written through.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(os.path.join(self.base, file.path), flags, 0o600)
        try:
            # A hole at the end, or all of a file whose chunks are still to come.
            if _put(fd, data, 0) < file.size:
                os.ftruncate(fd, file.size)
            if done:
                _finish(fd, file)
        finally:
            os.close(fd)

    def write(self, chunk: bytes, data: bytes) -> None:
        for file, offset in self.uses[chunk]:
            if len(file.chunks) == 1:
                self._create(file, data, done=True)
                continue
            fd = os.open(os.path.join(self.base, file.path), os.O_WRONLY | os.O_NOFOLLOW)
            try:
                _put(fd, data, offset)
                with self.lock:
                    self.left[file.path] -= 1
                    last = not self.left[file.path]
                if last:
                    _finish(fd, file)
            finally:
                os.close(fd)


def _put(fd: int, data: bytes, at: int) -> int:
    """Write `data` at `at` into a file of zeros, leaving out blocks that are zeros already.

    Returns where the last byte written ends.
    """
    written = 0
    for start in range(0, len(data), len(ZEROS)):
        block = data[start : start + len(ZEROS)]
        if block == ZEROS[: len(block)]:
            continue  # what is never written takes no space: sparse files stay sparse
        view, offset = memoryview(block), at + start
        while view:
            count = os.pwrite(fd, view, offset)
            view, offset = view[count:], offset + count
        written = offset
    return written


def _copy(old: bytes, file: Entry, new: bytes) -> None:
    source = os.open(old, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        target = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.ftruncate(target, os.fstat(source).st_size)
            at = 0
            while data := os.read(source, 1 << 20):
                _put(target, data, at)
                at += len(data)
            _finish(target, file)
        finally:
            os.close(target)
    finally:
        os.close(source)


def _finish(fd: int, file: Entry) -> None:
    os.fchmod(fd, file.mode)
    os.utime(fd, ns=(file.mtime_ns, file.mtime_ns))


def _remove(base: bytes, entry: Entry) -> None:
    path = os.path.join(base, entry.path)
    if entry.kind == "folder":
        os.rmdir(path)
    else:
        os.unlink(path)


def _kept(
    base: bytes,
    index: Index,
    present: list[Found],
    wanted: dict[bytes, Entry],
    pool: ThreadPoolExecutor,
) -> set[bytes]:
    """The paths whose file, folder or link can stay. Permissions and times are set later."""
    kept: set[bytes] = set()
    unknown: list[tuple[bytes, Entry]] = []
    for found in present:
        have, want = found.entry, wanted.get(found.entry.path)
        if want is None or have.kind != want.kind:
            continue
        if have.kind == "link":
            if have.target == want.target:
                kept.add(have.path)
        elif have.kind == "folder":
            kept.add(have.path)
        elif not want.target:  # a hard link is made again, to whatever its first path becomes
            known = index.chunks(found)
            if known == want.chunks:
                kept.add(have.path)
            elif known is None and have.size == want.size:
                # Not in the index, for example because an earlier restore was interrupted.
                unknown.append((have.path, want))

    def holds(item: tuple[bytes, Entry]) -> bool:
        path, want = item
        return tuple(c for c, _, _ in read_chunks(os.path.join(base, path))) == want.chunks

    kept.update(
        path for (path, _), same in zip(unknown, pool.map(holds, unknown), strict=True) if same
    )
    return kept


def _exchange(one: bytes, other: bytes) -> None:
    """Swap two folders in one step: nobody ever sees a state in between."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        failed = libc.renamex_np(one, other, 2)  # RENAME_SWAP
    else:
        failed = libc.renameat2(-100, one, -100, other, 2)  # AT_FDCWD, RENAME_EXCHANGE
    if failed:
        reason = os.strerror(ctypes.get_errno())
        raise SwapError(f"cannot swap {os.fsdecode(other)} ({reason}): restore it in place")


def _discard(tree: Path) -> None:
    """Remove a tree of our own, folders without write permission included."""
    if native is not None:
        native.remove_tree(os.fsencode(tree), THREADS)
        return
    os.chmod(tree, 0o700)
    for folder, inner, _ in os.walk(tree):
        for name in inner:
            path = os.path.join(folder, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    shutil.rmtree(tree)


def _carry_over(
    base: bytes, target: bytes, files: Iterable[Entry], have: dict[bytes, Entry]
) -> None:
    """Put unchanged files into the new tree without touching the old one."""
    linked: list[tuple[bytes, Entry, bytes]] = []
    for file in files:
        old, new = os.path.join(base, file.path), os.path.join(target, file.path)
        was = have[file.path]
        # A link shares mode and time with the old file: only one that needs neither changed.
        if (was.mode, was.mtime_ns) == (file.mode, file.mtime_ns):
            linked.append((old, file, new))
        else:
            _copy(old, file, new)
    if native is not None:
        for n in native.link_files([(old, new) for old, _, new in linked], THREADS):
            _copy(*linked[n])
        return
    for old, file, new in linked:
        if os.lstat(old).st_nlink == 1:
            os.link(old, new)
        else:
            _copy(old, file, new)


def _carry_ignored(
    base: bytes, target: bytes, folders: list[bytes], names: frozenset[bytes]
) -> None:
    """Link what is ignored into the new tree. The old one is left as it is until the swap."""
    for folder in folders:
        for name in names:
            old = os.path.join(base, folder, name)
            if os.path.lexists(old) and not os.path.islink(os.path.join(base, folder)):
                _link_tree(old, os.path.join(target, folder, name))


def _link_tree(old: bytes, new: bytes) -> None:
    info = os.lstat(old)
    if stat.S_ISLNK(info.st_mode):
        os.symlink(os.readlink(old), new)
    elif stat.S_ISDIR(info.st_mode):
        os.mkdir(new, 0o700)
        with os.scandir(old) as inside:
            for item in inside:
                _link_tree(item.path, os.path.join(new, item.name))
        os.chmod(new, stat.S_IMODE(info.st_mode))
    elif stat.S_ISREG(info.st_mode):
        os.link(old, new)


def _is_there(index: Index, present: list[Found], wanted: dict[bytes, Entry]) -> bool:
    """Whether the folder is the snapshot already, as far as the index and the file system say."""
    if len(present) != len(wanted):
        return False
    for found in present:
        want = wanted.get(found.entry.path)
        if want is None or msgspec.structs.replace(want, chunks=()) != found.entry:
            return False
        if want.kind == "file" and index.chunks(found) != want.chunks:
            return False
    return True


def _remember(
    root: Path, snapshot: str, raw: bytes, manifest: Manifest, ignore: frozenset[bytes]
) -> None:
    """Note what the folder holds now, so that the next save need not read it."""
    # Let the clock move on: files as young as the index would have to be read again next time.
    time.sleep(2 * TICK / 1e9)
    taken_ns = time.time_ns()
    chunks = {e.path: e.chunks for e in manifest.files()}
    if native is not None:  # the paths are known: only their stamps are wanted
        paths = list(chunks)
        looked = native.stamps(os.fsencode(root), paths, THREADS)
        stamps = {p: Stamp(*s) for p, s in zip(paths, looked, strict=True) if s}
    else:
        stamps = {f.entry.path: f.stamp for f in scan(root, ignore) if f.entry.kind == "file"}
    files = {p: (s, chunks[p]) for p, s in stamps.items() if p in chunks}
    Index(snapshot, taken_ns, files).store(root)
    keep_manifest(root, snapshot, raw)


@one_at_a_time
def restore(
    root: Path,
    remote: Remote,
    snapshot: str,
    *,
    overwrite: bool = False,
    in_place: bool = False,
    ignore: frozenset[bytes] = frozenset(),
    max_bytes: int = MOST_BYTES,
    max_entries: int = MOST_ENTRIES,
    workers: int = 8,
) -> Restored:
    """Make `root` equal to the snapshot.

    With `overwrite`, files that differ are replaced and files the snapshot does not have are
    deleted. Without it, a folder that holds anything is refused.

    The new tree is built beside `root` and takes its place with one rename, so a restore that is
    killed leaves the old tree or the new one. Whoever stands in `root` has to enter it again. With
    `in_place`, for a mount point, files are changed where they are, and a killed restore is
    finished by running it again.

    Names in `ignore` are not part of snapshots: what the folder holds under them stays, as long as
    the folder they are in is still there afterwards.
    """
    root = Path(os.path.realpath(root))
    base, report = os.fsencode(root), Restored()
    clock = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        report.seconds[name] = now - clock
        clock = now

    index = Index.load(root)
    at = index.snapshot
    raw = remote.manifest(snapshot, (at, kept_manifest(root, at) if at else b""))
    manifest = Manifest.decode(raw)
    if manifest.format != 1:
        raise packs.CorruptError("this snapshot is encrypted: a secret is needed")
    manifest.limit(entries=max_entries, size=max_bytes)
    lap("manifest")

    replace = root.exists()
    if replace and not root.is_dir():
        raise NotEmptyError(f"{root} is not a folder")
    present = scan(root, ignore) if replace else []
    if present and not overwrite:
        raise NotEmptyError(f"{root} is not empty")
    if replace and not in_place and os.path.ismount(root):
        raise SwapError(f"{root} is a mount point: restore it in place")
    wanted = {e.path: e for e in manifest.entries}
    if replace and _is_there(index, present, wanted):
        # Nothing to change: the folder keeps its files, and whoever stands in it stays there.
        if at != snapshot:
            _remember(root, snapshot, raw, manifest, ignore)
        lap("index")
        report.files = sum(1 for _ in manifest.files())
        return report
    if in_place:
        root.mkdir(parents=True, exist_ok=True)
        forget(root)  # until this is finished, nothing is known about the folder
        for found in present:
            if found.entry.kind == "folder":  # writable until its contents are right
                os.chmod(os.path.join(base, found.entry.path), 0o700)
    with ThreadPoolExecutor(workers) as pool:
        kept = _kept(base, index, present, wanted, pool)
    staging = root.parent / f".{root.name}.carryon-restore"
    target = base if in_place else os.fsencode(staging)
    if in_place:
        # Two files that are one now, and are not to be: only one of them may stay.
        inodes: set[int] = set()
        for found in present:
            if found.entry.kind == "file" and found.entry.path in kept:
                if found.stamp.inode in inodes:
                    kept.discard(found.entry.path)
                inodes.add(found.stamp.inode)
        for found in reversed(present):  # what a folder holds comes before the folder
            if found.entry.path not in kept:
                if (
                    found.entry.kind == "folder"
                    and ignore
                    and os.listdir(os.path.join(base, found.entry.path))
                ):
                    continue  # what is ignored lives on in it
                _remove(base, found.entry)
    else:
        if os.path.lexists(staging):  # left by a restore that was killed
            left = os.lstat(staging)
            # Anyone who can write beside `root` could put something else under this name.
            if not stat.S_ISDIR(left.st_mode) or left.st_uid != os.getuid():
                raise SwapError(f"{staging} is not a folder left by a restore: move it away")
            _discard(staging)
        staging.mkdir(parents=True)
    lap("compare")

    folders = [e for e in manifest.entries if e.kind == "folder"]
    for folder in folders:
        if not in_place or folder.path not in kept:
            os.mkdir(os.path.join(target, folder.path), 0o700)
    have = {f.entry.path: f.entry for f in present}
    if not in_place:
        kept &= {e.path for e in manifest.files()}
        _carry_over(base, target, (e for e in manifest.files() if e.path in kept), have)
        if replace and ignore:
            _carry_ignored(base, target, [b"", *(f.path for f in folders)], ignore)
    files = [e for e in manifest.files() if e.path not in kept and not e.target]
    places = remote.locate({chunk for file in files for chunk in file.chunks})
    writer = _Writer(target, files, {chunk: place.size for chunk, place in places.items()})
    lap("prepare")

    writing = threading.Semaphore(WRITERS)

    def fetch(part: _Range) -> int:
        body = memoryview(remote.fetch(part.pack, part.start, part.end - part.start))
        with writing:  # as many downloads as `workers` at once, but not as many writers
            for (start, length), chunks in part.frames.items():
                at_ = start - part.start
                for chunk, data in packs.unpack(remote.unseal(body[at_ : at_ + length]), chunks):
                    writer.write(chunk, data)
        return len(body)

    ranges = list(_ranges(places))
    with ThreadPoolExecutor(workers) as pool:
        report.fetched = sum(pool.map(fetch, ranges))
    report.requests = len(ranges)
    lap("fetch")

    for entry in manifest.files():
        if entry.target:
            os.link(os.path.join(target, entry.target), os.path.join(target, entry.path))
    for entry in manifest.entries:
        path = os.path.join(target, entry.path)
        if entry.kind == "link" and entry.path not in kept:
            os.symlink(entry.target, path)
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)
        elif entry.kind == "link" and in_place and have[entry.path].mtime_ns != entry.mtime_ns:
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)
        elif entry.kind == "file" and in_place and entry.path in kept:
            # What was carried over into a new tree has its mode and time already.
            was = have[entry.path]
            if (was.mode, was.mtime_ns) != (entry.mode, entry.mtime_ns):
                os.chmod(path, entry.mode)
                os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns))
    for folder in reversed(folders):
        path = os.path.join(target, folder.path)
        os.chmod(path, folder.mode)
        os.utime(path, ns=(folder.mtime_ns, folder.mtime_ns))
    if not in_place:
        if replace:
            os.chmod(target, stat.S_IMODE(os.stat(base).st_mode))
        # The one step that changes `root`. An empty folder is renamed over, which every file
        # system can do; one that holds something has to be swapped.
        if replace and os.listdir(base):
            _exchange(target, base)
            lap("swap")
            _discard(staging)
        else:
            os.rename(target, base)
    lap("finish")

    _remember(root, snapshot, raw, manifest, ignore)
    lap("index")
    report.files, report.written = sum(1 for _ in manifest.files()), len(files)
    return report
