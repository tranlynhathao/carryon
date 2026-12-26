"""A manifest as what differs from another one: a few entries instead of every file again."""

from __future__ import annotations

import msgspec

from .chunks import digest
from .tree import Entry, encode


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
    format: int = 1


def between(base: bytes, manifest: bytes) -> Delta:
    """Both list their entries in path order, so they are read side by side, and an entry is decoded
    only where the two differ. A large tree would otherwise take several times its size in objects.

    Should a manifest not be in order, the difference does not add up and is refused when applied.
    """
    if base == manifest:  # nothing to take apart
        return Delta(digest(manifest), [], [])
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
    """The manifest `delta` was taken to, byte for byte: entries are always in path order. Those
    that stay are copied as the bytes they are.

    It is as untrusted as one that arrives whole: whoever uses it decodes it with its checks.
    """
    path_of = msgspec.msgpack.Decoder(_Path).decode
    removed = set(delta.removed)
    changed = sorted(delta.changed, key=lambda e: e.path, reverse=True)  # the next one last
    entries: list[msgspec.Raw | Entry] = []
    whole = msgspec.msgpack.decode(base, type=_Encoded)
    for raw in whole.entries:
        path = path_of(raw).path
        while changed and changed[-1].path < path:
            entries.append(changed.pop())
        if changed and changed[-1].path == path:
            entries.append(changed.pop())
        elif path not in removed:
            entries.append(raw)
    entries += reversed(changed)
    manifest = encode(entries, len(entries), whole.format)
    if digest(manifest) != delta.tree:
        raise StaleBaseError("the difference does not apply to this base")
    return manifest
