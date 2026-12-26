"""What a workspace holds: its files, folders and links, without their contents."""

from __future__ import annotations

import heapq
import os
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Literal

import msgspec

STATE = b".carryon"  # the folder a workspace keeps its own index in; never part of a snapshot


MOST_ENTRIES = 2_000_000
MOST_BYTES = 64 << 30  # of files once restored, unless the caller allows more


class TooLargeError(ValueError):
    """A snapshot that holds more than the caller allows."""


class UnsafeManifestError(ValueError):
    """A manifest that would write outside the folder it is restored to."""


class Entry(msgspec.Struct, array_like=True, frozen=True):
    path: bytes
    """Relative, with "/" between parts. Bytes, because Linux file names need not be text."""
    kind: Literal["file", "folder", "link"]
    mode: int
    mtime_ns: int
    size: int = 0
    chunks: tuple[bytes, ...] = ()
    target: bytes = b""
    """What a link points to. For a file, the earlier path it is a hard link of."""


class Manifest(msgspec.Struct, array_like=True, frozen=True):
    entries: tuple[Entry, ...]
    format: Literal[1, 2, 3] = 1
    """3 for the envelope of an encrypted snapshot."""

    def encode(self) -> bytes:
        return msgspec.msgpack.encode(self)

    @staticmethod
    def decode(data: bytes) -> Manifest:
        manifest = msgspec.msgpack.decode(data, type=Manifest)
        check(manifest.entries)
        return manifest

    def size(self) -> int:
        """Bytes of the files, hard links counted once."""
        return sum(e.size for e in self.files() if not e.target)

    def limit(self, *, entries: int = MOST_ENTRIES, size: int = MOST_BYTES) -> None:
        if len(self.entries) > entries:
            raise TooLargeError(f"{len(self.entries)} entries, more than the {entries} allowed")
        if self.size() > size:
            raise TooLargeError(f"{self.size()} bytes of files, more than the {size} allowed")

    def files(self) -> Iterator[Entry]:
        return (e for e in self.entries if e.kind == "file")


def header(count: int) -> bytearray:
    """How an encoded manifest of `count` entries starts; `END` follows the last of them."""
    out = bytearray(b"\x92")  # a manifest is an array of two: its entries and its format
    if count < 16:
        out.append(0x90 | count)
    elif count < 1 << 16:
        out += b"\xdc" + count.to_bytes(2, "big")
    else:
        out += b"\xdd" + count.to_bytes(4, "big")
    return out


END = 1  # the format


def encode(entries: Iterable[Entry | msgspec.Raw], count: int, format: int = END) -> bytes:
    """`Manifest(tuple(entries)).encode()` of `count` entries, not all of them there at once."""
    out = header(count)
    encoder = msgspec.msgpack.Encoder()
    for entry in entries:
        encoder.encode_into(entry, out, -1)
    out.append(format)
    return bytes(out)


class Stamp(msgspec.Struct, array_like=True, frozen=True):
    """Changes whenever a file does, as far as the file system can tell."""

    size: int
    mtime_ns: int
    ctime_ns: int
    inode: int

    @staticmethod
    def of(info: os.stat_result) -> Stamp:
        return Stamp(info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)


class Found(msgspec.Struct, frozen=True):
    entry: Entry
    stamp: Stamp
    linked: bool = False  # a file that has other names too


def walk(root: Path, ignore: frozenset[bytes] = frozenset()) -> Iterator[Found]:
    """Everything below `root`, one at a time in path order, so folders come before what they hold.

    Sockets and devices are left out.

    `ignore` holds names, such as b"node_modules", that are skipped wherever they appear.
    """
    skip, base = ignore | {STATE}, os.fsencode(root)
    ahead: list[tuple[bytes, os.DirEntry[bytes]]] = []  # a heap of what was listed, by path
    first: dict[tuple[int, int], bytes] = {}  # the first path of a file that has more than one

    def look_into(folder: bytes) -> None:
        with os.scandir(os.path.join(base, folder)) as listing:
            for item in listing:
                if item.name not in skip:
                    path = folder + b"/" + item.name if folder else item.name
                    heapq.heappush(ahead, (path, item))

    look_into(b"")
    while ahead:
        path, item = heapq.heappop(ahead)
        info = item.stat(follow_symlinks=False)
        mode = stat.S_IMODE(info.st_mode) & 0o777
        if stat.S_ISDIR(info.st_mode):
            entry = Entry(path, "folder", mode, info.st_mtime_ns)
            look_into(path)
        elif stat.S_ISLNK(info.st_mode):
            entry = Entry(path, "link", mode, info.st_mtime_ns, target=os.readlink(item.path))
        elif stat.S_ISREG(info.st_mode):
            entry = Entry(path, "file", mode, info.st_mtime_ns, info.st_size)
            if info.st_nlink > 1:
                target = first.setdefault((info.st_dev, info.st_ino), path)
                if target != path:
                    entry = msgspec.structs.replace(entry, target=target)
        else:
            continue
        yield Found(entry, Stamp.of(info), entry.kind == "file" and info.st_nlink > 1)


def scan(root: Path, ignore: frozenset[bytes] = frozenset()) -> list[Found]:
    """All that `walk` finds."""
    return list(walk(root, ignore))


def check(entries: Iterable[Entry]) -> None:
    """Refuse entries that could leave the folder they are restored to, or give more than a plain
    mode: no set-user-id, set-group-id or sticky bit.

    Each entry must lie in a folder of the same manifest. A path through a link, such as "a/passwd"
    with "a" a link to /etc, is refused that way, because "a" is no folder.
    """
    folders, seen = {b""}, set()
    files: dict[bytes, Entry] = {}
    for entry in entries:
        parent, _, name = entry.path.rpartition(b"/")
        if (
            entry.path.startswith(b"/")  # "/out" would otherwise pass as "out" in the top folder
            or name in (b"", b".", b"..")
            or b"\0" in entry.path
            or STATE in entry.path.split(b"/")
        ):
            raise UnsafeManifestError(f"unsafe path {os.fsdecode(entry.path)!r}")
        if parent not in folders:
            raise UnsafeManifestError(f"{os.fsdecode(entry.path)!r} is not in a known folder")
        if entry.mode & ~0o777 or not -(2**62) < entry.mtime_ns < 2**62 or entry.size < 0:
            raise UnsafeManifestError(f"{os.fsdecode(entry.path)!r} has an impossible mode or time")
        if entry.path in seen:
            raise UnsafeManifestError(f"{os.fsdecode(entry.path)!r} appears twice")
        seen.add(entry.path)
        if entry.kind == "folder":
            folders.add(entry.path)
        elif entry.kind == "link" and (not entry.target or b"\0" in entry.target):
            raise UnsafeManifestError(f"{os.fsdecode(entry.path)!r} points nowhere possible")
        elif entry.kind == "file":
            if entry.target and not _same_file(files.get(entry.target), entry):
                raise UnsafeManifestError(f"{os.fsdecode(entry.path)!r} links to no such file")
            files[entry.path] = entry


def _same_file(first: Entry | None, again: Entry) -> bool:
    if first is None or first.target:
        return False
    return (first.mode, first.mtime_ns, first.size, first.chunks) == (
        again.mode,
        again.mtime_ns,
        again.size,
        again.chunks,
    )
