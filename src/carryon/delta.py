"""A manifest as what differs from another one: a few entries instead of every file again."""

from __future__ import annotations

import msgspec

from .chunks import digest
from .tree import Entry, Manifest


class StaleBaseError(ValueError):
    """The base is not the one the difference was taken from."""


class Delta(msgspec.Struct, array_like=True):
    tree: bytes
    """The hash of the whole manifest, once the difference is applied."""
    removed: list[bytes]
    changed: list[Entry]


class _Path(msgspec.Struct, array_like=True):
    path: bytes  # of an entry: what follows it is skipped


class _Encoded(msgspec.Struct, array_like=True):
    """A manifest whose entries are left as the bytes they are."""

    entries: list[msgspec.Raw]


def between(base: bytes, manifest: bytes) -> Delta:
    """Both list their entries in path order, so they are read side by side, and an entry is decoded
    only where the two differ. A large tree would otherwise take several times its size in objects.

    Should a manifest not be in order, the difference does not add up and is refused when applied.
    """
    old, new = (msgspec.msgpack.decode(m, type=_Encoded).entries for m in (base, manifest))
    path_of = msgspec.msgpack.Decoder(_Path).decode
    removed: list[bytes] = []
    changed: list[Entry] = []
    at = 0
    for raw in new:
        if at < len(old) and memoryview(old[at]) == memoryview(raw):
            at += 1
            continue
        path = path_of(raw).path
        while at < len(old) and (gone := path_of(old[at]).path) < path:
            removed.append(gone)
            at += 1
        if at < len(old) and path_of(old[at]).path == path:
            at += 1
            if memoryview(old[at - 1]) == memoryview(raw):
                continue
        changed.append(msgspec.msgpack.decode(raw, type=Entry))
    removed += (path_of(raw).path for raw in old[at:])
    return Delta(digest(manifest), removed, changed)


def apply(base: bytes, delta: Delta) -> bytes:
    """The manifest `delta` was taken to, byte for byte: entries are always in path order.

    It is as untrusted as one that arrives whole: whoever uses it decodes it with its checks.
    """
    entries = {e.path: e for e in _read(base)}
    for path in delta.removed:
        entries.pop(path, None)
    entries.update((e.path, e) for e in delta.changed)
    manifest = Manifest(tuple(entries[path] for path in sorted(entries))).encode()
    if digest(manifest) != delta.tree:
        raise StaleBaseError("the difference does not apply to this base")
    return manifest


def _read(manifest: bytes) -> tuple[Entry, ...]:
    """The entries of a manifest that was checked when it was made or stored."""
    return msgspec.msgpack.decode(manifest, type=Manifest).entries
