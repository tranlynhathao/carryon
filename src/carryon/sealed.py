"""Encryption on the client: the store keeps what it cannot read.

Wraps any Remote. Frames and manifests are sealed with AES-GCM and chunks are known to the store by
a keyed hash, so that it cannot test a guess about their contents. What it still sees: the notes of
snapshots, how many chunks there are, their sizes, and which of them two snapshots share.

The nonce of a message is a keyed hash of the message, so that sealing is repeatable. It tells the
store only that two messages are equal.

A store, or a service, that answers with something else is found out. Each snapshot seals its
workspace, its parent, its tree, and the snapshot that was newest when it was made with a number one
higher: a chain the service cannot write. A snapshot's id is a hash of all that, so one given for
another or taken from another workspace does not fit. The client also remembers the list it has seen
of each workspace: none of those may disappear or change places, and what was added since has to
hang together down to one of them. A client with no memory of a workspace cannot tell that snapshots
are being kept from it or listed out of order.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Collection
from pathlib import Path
from typing import Literal

import msgspec
from blake3 import blake3
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import packs
from .chunks import LARGEST, digest
from .client import ServiceError
from .remote import MissingChunksError, Pack, Place, Remote
from .tree import Entry, Manifest
from .wire import SnapshotInfo, snapshot_id

NONCE = 12
FORMAT: Literal[3] = 3


class TamperedError(packs.CorruptError):
    """The store or the service answered with something other than what was saved."""


class UnsealedError(packs.CorruptError):
    pass


class Head(msgspec.Struct, array_like=True):
    """What a snapshot says of itself, sealed."""

    workspace: str
    parent: str  # the snapshot its tree came from
    previous: str  # the newest of the workspace when it was made
    number: int  # one more than that one's
    manifest: bytes  # digest


class Sealed:
    def __init__(
        self,
        inner: Remote,
        secret: bytes,
        state: Path | None = None,
        service: str = "",
    ) -> None:
        """`state` is a folder of this user's where the newest snapshot seen of each workspace is
        noted, for the workspaces of `service`. Without it that lasts as long as this object."""
        if len(secret) < 32:
            raise ValueError("a secret has at least 32 random bytes")

        def derive(purpose: str) -> bytes:
            return blake3(secret, derive_key_context=f"carryon 2026 {purpose}").digest()

        self.inner = inner
        self._names, self._nonces = derive("chunk ids"), derive("nonces")
        self._cipher = AESGCM(derive("frames and manifests"))
        self.workspace = workspace = inner.workspace
        self._heads: dict[str, Head] = {}
        self._listed: set[str] = set()
        # The snapshots seen, oldest first, with their numbers where those have been read.
        self._seen: dict[str, int] = {}
        self._note: Path | None = None
        if state is not None:
            name = blake3(f"{service}\0{workspace}".encode(), key=derive("memory")).hexdigest()
            self._note = state / name[:32]
            if self._note.exists():
                self._seen = msgspec.json.decode(self._note.read_bytes(), type=dict[str, int])

    def missing(self, chunks: Collection[bytes]) -> set[bytes]:
        known = self._hide(chunks)
        return {known[h] for h in self.inner.missing(known.keys())}

    def renew(self, snapshot: str) -> bool:
        return self.inner.renew(snapshot)

    def upload(self, pack: Pack) -> None:
        body, moved = bytearray(), dict[tuple[int, int], tuple[int, int]]()
        places: dict[bytes, Place] = {}
        for chunk, p in pack.places.items():
            where = moved.get((p.start, p.length))
            if where is None:
                sealed = self._seal(pack.body[p.start : p.start + p.length])
                where = moved[p.start, p.length] = len(body), len(sealed)
                body.extend(sealed)
            places[chunk] = Place(b"", *where, p.offset, p.size)
        name = digest(bytes(body))
        self.inner.upload(
            Pack(
                name,
                bytes(body),
                {
                    self._name(c): Place(name, p.start, p.length, p.offset, p.size)
                    for c, p in places.items()
                },
            )
        )

    def commit(self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b"") -> str:
        """The store gets the chunks it has to keep, and the manifest as more chunks of them."""
        before = None
        if parent:
            with contextlib.suppress(ServiceError, KeyError):  # deleted since it was made
                before = self._head(parent)
        if before and (before.workspace, before.manifest) == (self.workspace, digest(manifest)):
            return parent  # nothing has changed since
        listed = self.snapshots()
        previous = listed[0].id if listed else ""
        number = self._seen.get(previous) or 0
        if previous and not number and (newest := self._head(previous)):
            number = newest.number
        head = Head(self.workspace, parent, previous, number + 1, digest(manifest))
        sealed_head = self._seal(msgspec.msgpack.encode(head))
        chunks = {c for f in Manifest.decode(manifest).files() for c in f.chunks}
        hidden = self._hide(chunks)
        blob = self._seal(packs.compress(manifest))
        pieces = [blob[at : at + LARGEST] for at in range(0, len(blob), LARGEST)]
        pieces.append(sealed_head)
        ids = [digest(piece) for piece in pieces]
        if absent := self.inner.missing(ids):
            self.inner.upload(
                packs.build((i, p) for i, p in zip(ids, pieces, strict=True) if i in absent)
            )
        try:
            size = sum(p.size for p in self.inner.locate(hidden.keys()).values())
            outer = Manifest(
                (
                    Entry(b"chunks", "file", 0o600, 0, size, tuple(sorted(hidden))),
                    Entry(b"head", "file", 0o600, 0, len(sealed_head), (ids[-1],)),
                    Entry(b"manifest", "file", 0o600, 0, len(blob), tuple(ids[:-1])),
                ),
                format=FORMAT,
            ).encode()
            snapshot = self.inner.commit(outer, parent, note)
        except MissingChunksError as e:
            raise MissingChunksError([hidden.get(c, c) for c in e.chunks]) from e
        if snapshot != snapshot_id(self.workspace, parent, outer):
            raise TamperedError("the service named the snapshot as something it is not")
        self._heads[snapshot] = head
        self._seen[snapshot] = head.number
        self._write()
        return snapshot

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        head, outer = self._read(snapshot)
        if snapshot in self._listed and head.workspace != self.workspace:
            raise TamperedError(f"snapshot {snapshot[:12]} is listed where it was not saved")
        blob = self._pieces(outer.entries[-1].chunks)
        manifest = packs.decompress(self._open(blob), 1 << 30)
        if digest(manifest) != head.manifest:
            raise TamperedError(f"snapshot {snapshot[:12]} holds another tree than it was made of")
        return manifest

    def snapshots(self) -> list[SnapshotInfo]:
        """The service's list, once it fits what has been seen before."""
        listed = self.inner.snapshots()
        known = {s.id: s for s in listed}
        oldest_first = [s.id for s in reversed(listed)]
        kept = [i for i in oldest_first if i in self._seen]
        if len(kept) < len(self._seen):
            gone = next(i for i in self._seen if i not in known)
            raise TamperedError(self._doubt(f"snapshot {gone[:12]}, seen before, is gone"))
        if kept != list(self._seen):
            raise TamperedError(self._doubt("snapshots have changed places"))
        numbers = dict(self._seen)
        # Without a memory only the newest is looked at. With one, everything new has to open and
        # to follow on the one it says was newest before it.
        sealed = any(numbers.values())
        for one in [s.id for s in listed if s.id not in numbers] if numbers else oldest_first[-1:]:
            head = self._checked(one, known)
            if not head:
                if sealed:
                    what = f"snapshot {one[:12]} was saved without the secret"
                    raise TamperedError(self._doubt(what))
                continue
            numbers[one] = head.number
            if not self._seen or not head.previous:
                continue
            if head.previous not in known:
                raise TamperedError(self._doubt(f"the chain below {one[:12]} is cut"))
            below = numbers.get(head.previous)
            if not below and (before := self._checked(head.previous, known)):
                below = before.number
            if below and head.number != below + 1:
                raise TamperedError(self._doubt(f"the chain does not hold at {one[:12]}"))
        self._listed = set(known)
        seen = {i: numbers.get(i, 0) for i in oldest_first}
        if seen != self._seen:
            self._seen = seen
            self._write()
        return listed

    def forget(self, snapshot: str) -> None:
        """The user deleted `snapshot`: its absence is not to be held against the service."""
        if self._seen.pop(snapshot, None) is not None:
            self._write()

    def _checked(self, snapshot: str, listed: dict[str, SnapshotInfo]) -> Head | None:
        head = self._head(snapshot)
        if head and (head.workspace, head.parent) != (self.workspace, listed[snapshot].parent):
            raise TamperedError(f"snapshot {snapshot[:12]} is listed where it was not saved")
        return head

    def _head(self, snapshot: str) -> Head | None:
        """Nothing for a snapshot that was saved without the secret. One that the service does not
        give is an error: nothing is taken on trust."""
        if snapshot not in self._heads:
            with contextlib.suppress(UnsealedError):
                self._read(snapshot)
        return self._heads.get(snapshot)

    def _read(self, snapshot: str) -> tuple[Head, Manifest]:
        """What the snapshot of this id says, after making sure that it is the one."""
        raw = self.inner.manifest(snapshot)
        outer = Manifest.decode(raw)
        if outer.format != FORMAT:
            raise UnsealedError("this snapshot is not encrypted, or was made before 0.1.0")
        head = msgspec.msgpack.decode(self._open(self._pieces(outer.entries[1].chunks)), type=Head)
        if snapshot != snapshot_id(head.workspace, head.parent, raw):
            raise TamperedError(f"what came for snapshot {snapshot[:12]} was not saved under it")
        self._heads[snapshot] = head
        return head, outer

    def _pieces(self, ids: tuple[bytes, ...]) -> bytes:
        places = self.inner.locate(set(ids))
        pieces: dict[bytes, bytes] = {}
        for chunk, p in places.items():
            frame = self.inner.fetch(p.pack, p.start, p.length)
            pieces.update(packs.unpack(frame, {chunk: p}))
        return b"".join(pieces[i] for i in ids)

    def _write(self) -> None:
        if not self._note:
            return
        self._note.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        written = self._note.with_suffix(f".{os.getpid()}")
        written.write_bytes(msgspec.json.encode(self._seen))
        written.replace(self._note)

    def _doubt(self, what: str) -> str:
        where = f". If snapshots were deleted on purpose, remove {self._note}" if self._note else ""
        return f"the service or the store does not agree with what was seen: {what}{where}"

    def locate(self, chunks: Collection[bytes]) -> dict[bytes, Place]:
        hidden = self._hide(chunks)
        return {hidden[h]: place for h, place in self.inner.locate(hidden.keys()).items()}

    def fetch(self, pack: bytes, start: int, length: int) -> bytes | bytearray:
        return self.inner.fetch(pack, start, length)

    def unseal(self, frame: bytes | memoryview) -> bytes:
        return self._open(bytes(frame))

    def _name(self, chunk: bytes) -> bytes:
        return blake3(chunk, key=self._names).digest()

    def _hide(self, chunks: Collection[bytes]) -> dict[bytes, bytes]:
        return {self._name(c): c for c in chunks}

    def _seal(self, data: bytes) -> bytes:
        nonce = blake3(data, key=self._nonces).digest()[:NONCE]
        return nonce + self._cipher.encrypt(nonce, data, None)

    def _open(self, data: bytes) -> bytes:
        try:
            return self._cipher.decrypt(data[:NONCE], data[NONCE:], None)
        except (InvalidTag, ValueError):
            raise packs.CorruptError("wrong secret, or the stored data was changed") from None
