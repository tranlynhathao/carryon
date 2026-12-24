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


def between(base: bytes, manifest: bytes) -> Delta:
    old = {e.path: e for e in _read(base)}
    new = _read(manifest)
    changed = [e for e in new if old.get(e.path) != e]
    return Delta(digest(manifest), sorted(old.keys() - {e.path for e in new}), changed)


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
