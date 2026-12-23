"""Restoring: make a folder equal to a snapshot, fetching only what it does not hold already."""

from __future__ import annotations

import os
import threading
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import msgspec

from . import packs
from .chunks import read_chunks
from .index import TICK, Index, forget
from .remote import Place, Remote
from .tree import Entry, Found, Manifest, scan

GAP = 256 << 10  # unwanted bytes worth reading over to save a request
RANGE = 8 << 20  # the most one request asks for


class NotEmptyError(FileExistsError):
    """The folder holds something that restoring would delete."""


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
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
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
                view, at = memoryview(data), offset
                while view:
                    count = os.pwrite(fd, view, at)
                    view, at = view[count:], at + count
                with self.lock:
                    self.left[file.path] -= 1
                    last = not self.left[file.path]
                if last:
                    _finish(fd, file)
            finally:
                os.close(fd)


def _finish(fd: int, file: Entry) -> None:
    os.fchmod(fd, file.mode)
    os.utime(fd, ns=(file.mtime_ns, file.mtime_ns))


def _remove(base: bytes, entry: Entry) -> None:
    path = os.path.join(base, entry.path)
    if entry.kind == "folder":
        os.rmdir(path)
    else:
        os.unlink(path)


def _is_same(base: bytes, index: Index, found: Found, want: Entry | None) -> bool:
    """Whether a file, folder or link can stay. Permissions and times are set later."""
    have = found.entry
    if want is None or have.kind != want.kind:
        return False
    if have.kind == "link":
        return have.target == want.target
    if have.kind == "folder":
        return True
    if (known := index.chunks(found)) is None and have.size == want.size:
        # Not in the index, for example because an earlier restore was interrupted.
        known = tuple(chunk for chunk, _, _ in read_chunks(os.path.join(base, have.path)))
    return known == want.chunks


def restore(
    root: Path, remote: Remote, snapshot: str, *, overwrite: bool = False, workers: int = 16
) -> Restored:
    """Make `root` equal to the snapshot.

    With `overwrite`, files that differ are replaced and files the snapshot does not have are
    deleted. Without it, a folder that holds anything is refused.
    """
    base, report = os.fsencode(root), Restored()
    clock = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        report.seconds[name] = now - clock
        clock = now

    manifest = Manifest.decode(remote.manifest(snapshot))
    lap("manifest")

    root.mkdir(parents=True, exist_ok=True)
    present = scan(root)
    if present and not overwrite:
        raise NotEmptyError(f"{root} is not empty")
    index = Index.load(root)
    forget(root)  # until this is finished, nothing is known about the folder
    wanted = {e.path: e for e in manifest.entries}
    for found in present:
        if found.entry.kind == "folder":  # writable until its contents are right
            os.chmod(os.path.join(base, found.entry.path), 0o700)
    with ThreadPoolExecutor(workers) as pool:
        same = pool.map(lambda f: _is_same(base, index, f, wanted.get(f.entry.path)), present)
        kept = {f.entry.path for f, stays in zip(present, same, strict=True) if stays}
    for found in reversed(present):  # what a folder holds comes before the folder
        if found.entry.path not in kept:
            _remove(base, found.entry)
    lap("compare")

    folders = [e for e in manifest.entries if e.kind == "folder"]
    for folder in folders:
        if folder.path not in kept:
            os.mkdir(os.path.join(base, folder.path), 0o700)
    files = [e for e in manifest.files() if e.path not in kept]
    places = remote.locate({chunk for file in files for chunk in file.chunks})
    writer = _Writer(base, files, {chunk: place.size for chunk, place in places.items()})
    lap("prepare")

    def fetch(part: _Range) -> int:
        body = memoryview(remote.fetch(part.pack, part.start, part.end - part.start))
        for (start, length), chunks in part.frames.items():
            at = start - part.start
            for chunk, data in packs.unpack(body[at : at + length], chunks):
                writer.write(chunk, data)
        return len(body)

    ranges = list(_ranges(places))
    with ThreadPoolExecutor(workers) as pool:
        report.fetched = sum(pool.map(fetch, ranges))
    report.requests = len(ranges)
    lap("fetch")

    for entry in manifest.entries:
        path = os.path.join(base, entry.path)
        if entry.kind == "link" and entry.path not in kept:
            os.symlink(entry.target, path)
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)
        elif entry.kind == "file" and entry.path in kept:
            os.chmod(path, entry.mode)
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns))
    for folder in reversed(folders):
        path = os.path.join(base, folder.path)
        os.chmod(path, folder.mode)
        os.utime(path, ns=(folder.mtime_ns, folder.mtime_ns))
    lap("finish")

    # Let the clock move on: files as young as the index would have to be read again next time.
    time.sleep(2 * TICK / 1e9)
    taken_ns = time.time_ns()
    chunks = {e.path: e.chunks for e in manifest.files()}
    stamps = {f.entry.path: f.stamp for f in scan(root) if f.entry.kind == "file"}
    Index(snapshot, taken_ns, {p: (s, chunks[p]) for p, s in stamps.items() if p in chunks}).store(
        root
    )
    lap("index")
    report.files, report.written = len(chunks), len(files)
    return report
