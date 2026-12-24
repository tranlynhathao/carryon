"""What a workspace holds: its files, folders and links, without their contents."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Literal

import msgspec

STATE = b".carryon"  # the folder a workspace keeps its own index in; never part of a snapshot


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


class Manifest(msgspec.Struct, array_like=True, frozen=True):
    entries: tuple[Entry, ...]
    format: Literal[1] = 1

    def encode(self) -> bytes:
        return msgspec.msgpack.encode(self)

    @staticmethod
    def decode(data: bytes) -> Manifest:
        manifest = msgspec.msgpack.decode(data, type=Manifest)
        check(manifest.entries)
        return manifest

    def files(self) -> Iterator[Entry]:
        return (e for e in self.entries if e.kind == "file")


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


def scan(root: Path, ignore: frozenset[bytes] = frozenset()) -> list[Found]:
    """Everything below `root`, folders before what they hold. Sockets and devices are left out.

    `ignore` holds names, such as b"node_modules", that are skipped wherever they appear.
    """
    skip = ignore | {STATE}
    found: list[Found] = []
    folders = [b""]
    while folders:
        folder = folders.pop()
        with os.scandir(os.path.join(os.fsencode(root), folder)) as listing:
            items = sorted((i for i in listing if i.name not in skip), key=lambda i: i.name)
        for item in items:
            path = folder + b"/" + item.name if folder else item.name
            info = item.stat(follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode) & 0o777
            if stat.S_ISDIR(info.st_mode):
                entry = Entry(path, "folder", mode, info.st_mtime_ns)
                folders.append(path)
            elif stat.S_ISLNK(info.st_mode):
                entry = Entry(path, "link", mode, info.st_mtime_ns, target=os.readlink(item.path))
            elif stat.S_ISREG(info.st_mode):
                entry = Entry(path, "file", mode, info.st_mtime_ns, info.st_size)
            else:
                continue
            found.append(Found(entry, Stamp.of(info)))
    return found


def check(entries: Iterable[Entry]) -> None:
    """Refuse entries that could leave the folder they are restored to, or give more than a plain
    mode: no set-user-id, set-group-id or sticky bit.

    Each entry must lie in a folder of the same manifest. A path through a link, such as "a/passwd"
    with "a" a link to /etc, is refused that way, because "a" is no folder.
    """
    folders, seen = {b""}, set()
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
