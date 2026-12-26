"""Encryption on the client: the store keeps what it cannot read.

Wraps any Remote. Frames and manifests are sealed with AES-GCM and chunks are known to the store by
a keyed hash, so that it cannot test a guess about their contents. A manifest is cut where its
content says so and each part sealed on its own, so that a turn uploads the parts it changed.
What the store still sees: the notes of snapshots, how many chunks and parts there are, their sizes,
and which of them two snapshots share.

The nonce of a message is a keyed hash of the message, so that sealing is repeatable. It tells the
store only that two messages are equal.

A store, or a service, that answers with something else is found out. Each snapshot seals its
workspace, its parent, its tree, and the snapshot that was newest when it was made with a number one
higher: a chain the service cannot write. A snapshot's id is a hash of all that, so one given for
another or taken from another workspace does not fit. The client also remembers the list it has seen
of each workspace: none of those may disappear or change places, and what was added since has to
hang together down to one of them. A client with no memory of a workspace cannot tell that snapshots
are being kept from it or listed out of order.

Snapshots that are pruned are first named in a new one, sealed like the rest: their absence is then
no fault. Only a holder of the secret can name them so.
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
from .chunks import cut, digest, mask_for
from .client import ServiceError
from .remote import MissingChunksError, Pack, Place, Remote
from .tree import Entry, Manifest
from .wire import SnapshotInfo, snapshot_id

NONCE = 12
FORMAT: Literal[3] = 3
PART = (2 << 10, 64 << 10, mask_for(8 << 10))  # smallest, largest and average part of a manifest
PRUNED = "carryon: older turns removed"  # the note of a snapshot that names what was pruned
SHORT = 8  # bytes of an id that name it there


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
    dropped: bytes = b""  # the ids of all that was pruned, `SHORT` bytes of each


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

    def commit(
        self,
        manifest: bytes,
        parent: str = "",
        note: str = "",
        base: bytes = b"",
        dropped: bytes = b"",
    ) -> str:
        """The store gets the chunks it has to keep, and the manifest as more chunks of them."""
        before = None
        if parent:
            with contextlib.suppress(ServiceError, KeyError):  # deleted since it was made
                before = self._head(parent)
        same = before and (before.workspace, before.manifest) == (self.workspace, digest(manifest))
        if same and not dropped:
            return parent  # nothing has changed since
        listed = self.snapshots()
        previous = listed[0].id if listed else ""
        number = self._seen.get(previous) or 0
        if previous and not number and (newest := self._head(previous)):
            number = newest.number
        head = Head(self.workspace, parent, previous, number + 1, digest(manifest), dropped)
        sealed_head = self._seal(msgspec.msgpack.encode(head))
        chunks = {c for f in Manifest.decode(manifest).files() for c in f.chunks}
        hidden = self._hide(chunks)
        pieces, at = [], 0
        for end in cut(manifest, *PART):
            pieces.append(self._seal(packs.compress(manifest[at:end])))
            at = end
        pieces.append(sealed_head)
        ids = [digest(piece) for piece in pieces]
        fresh = dict(zip(ids, pieces, strict=True))
        if absent := self.inner.missing(fresh.keys()):
            self.inner.upload(packs.build((i, p) for i, p in fresh.items() if i in absent))
        try:
            places = self.inner.locate(hidden.keys())
            # Listed by their first byte, so that the list of one turn differs little from the
            # last, and the service can keep it as that difference.
            # Some eight to a group: a turn then changes few of the groups.
            bits = min((len(hidden) // 8).bit_length(), 16)
            groups: dict[int, list[bytes]] = {}
            for chunk in sorted(hidden):
                groups.setdefault(int.from_bytes(chunk[:2]) >> (16 - bits), []).append(chunk)
            listed_chunks = [
                Entry(
                    b"chunks-%04x" % first,
                    "file",
                    0o600,
                    0,
                    sum(places[c].size for c in group if c in places),
                    tuple(group),
                )
                for first, group in groups.items()
            ]
            sizes = [len(piece) for piece in pieces[:-1]]
            outer = Manifest(
                (
                    *listed_chunks,
                    Entry(b"head", "file", 0o600, 0, len(sealed_head), (ids[-1],)),
                    Entry(b"parts", "file", 0o600, 0, sum(sizes), tuple(ids[:-1])),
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

    def drop(self, snapshots: Collection[str]) -> str:
        """Name snapshots that are about to be deleted, in a snapshot that repeats the newest."""
        listed = self.snapshots()
        newest = listed[0].id
        dropped = self._dropped(listed)
        dropped.update(bytes.fromhex(s)[:SHORT] for s in snapshots)
        return self.commit(self.manifest(newest), newest, PRUNED, dropped=b"".join(sorted(dropped)))

    def _dropped(self, listed: list[SnapshotInfo]) -> set[bytes]:
        """What the listed snapshots that say so have named as pruned."""
        dropped: set[bytes] = set()
        known = {s.id: s for s in listed}
        for one in (s.id for s in listed if s.note == PRUNED):
            if head := self._checked(one, known):
                ids = head.dropped
                dropped.update(ids[at : at + SHORT] for at in range(0, len(ids), SHORT))
        return dropped

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        head, outer = self._read(snapshot)
        if snapshot in self._listed and head.workspace != self.workspace:
            raise TamperedError(f"snapshot {snapshot[:12]} is listed where it was not saved")
        last = outer.entries[-1]
        pieces = self._pieces(last.chunks)
        # Until 0.2.0 the manifest was sealed whole, and cut into chunks afterwards.
        sealed = pieces if last.path == b"parts" else [b"".join(pieces)]
        manifest = b"".join(packs.decompress(self._open(s), 1 << 30) for s in sealed)
        if digest(manifest) != head.manifest:
            raise TamperedError(f"snapshot {snapshot[:12]} holds another tree than it was made of")
        return manifest

    def snapshots(self) -> list[SnapshotInfo]:
        """The service's list, once it fits what has been seen before."""
        listed = self.inner.snapshots()
        known = {s.id: s for s in listed}
        oldest_first = [s.id for s in reversed(listed)]
        kept = [i for i in oldest_first if i in self._seen]
        gone = [i for i in self._seen if i not in known]
        pruned = self._dropped(listed) if gone else set[bytes]()
        for one in gone:
            if bytes.fromhex(one)[:SHORT] not in pruned:
                raise TamperedError(self._doubt(f"snapshot {one[:12]}, seen before, is gone"))
        if kept != [i for i in self._seen if i in known]:
            raise TamperedError(self._doubt("snapshots have changed places"))
        numbers = {i: n for i, n in self._seen.items() if i in known}
        # Without a memory only the newest is looked at. With one, everything new has to open and
        # to follow on the one it says was newest before it.
        sealed = any(self._seen.values())
        new = [s.id for s in listed if s.id not in numbers]
        for one in new if self._seen else oldest_first[-1:]:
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
                pruned = pruned or self._dropped(listed)
                if bytes.fromhex(head.previous)[:SHORT] in pruned:
                    continue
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
        entry = next((e for e in outer.entries if e.path == b"head"), None)
        if not entry:
            raise UnsealedError("this snapshot is not encrypted, or was made before 0.1.0")
        head = msgspec.msgpack.decode(self._open(b"".join(self._pieces(entry.chunks))), type=Head)
        if snapshot != snapshot_id(head.workspace, head.parent, raw):
            raise TamperedError(f"what came for snapshot {snapshot[:12]} was not saved under it")
        self._heads[snapshot] = head
        return head, outer

    def _pieces(self, ids: tuple[bytes, ...]) -> list[bytes]:
        """The chunks of these ids, each frame that holds some of them fetched once."""
        frames: dict[tuple[bytes, int, int], dict[bytes, Place]] = {}
        for chunk, p in self.inner.locate(set(ids)).items():
            frames.setdefault((p.pack, p.start, p.length), {})[chunk] = p
        pieces: dict[bytes, bytes] = {}
        for where, chunks in frames.items():
            pieces.update(packs.unpack(self.inner.fetch(*where), chunks))
        return [pieces[i] for i in ids]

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
