"""Encryption on the client: the store keeps what it cannot read.

Wraps any Remote. Frames and manifests are sealed with AES-GCM and chunks are known to the store by
a keyed hash, so that it cannot test a guess about their contents. What it still sees: the notes of
snapshots, how many chunks there are, their sizes, and which of them two snapshots share.

The nonce of a message is a keyed hash of the message, so that sealing is repeatable: the same tree
saved twice is one snapshot. It tells the store only that two messages are equal.
"""

from __future__ import annotations

from collections.abc import Collection

from blake3 import blake3
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import packs
from .chunks import LARGEST, digest
from .remote import MissingChunksError, Pack, Place, Remote
from .tree import Entry, Manifest
from .wire import SnapshotInfo

NONCE = 12


class Sealed:
    def __init__(self, inner: Remote, secret: bytes) -> None:
        if len(secret) < 32:
            raise ValueError("a secret has at least 32 random bytes")

        def derive(purpose: str) -> bytes:
            return blake3(secret, derive_key_context=f"carryon 2026 {purpose}").digest()

        self.inner = inner
        self._names, self._nonces = derive("chunk ids"), derive("nonces")
        self._cipher = AESGCM(derive("frames and manifests"))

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
        chunks = {c for f in Manifest.decode(manifest).files() for c in f.chunks}
        hidden = self._hide(chunks)
        blob = self._seal(packs.compress(manifest))
        pieces = [blob[at : at + LARGEST] for at in range(0, len(blob), LARGEST)]
        ids = [digest(piece) for piece in pieces]
        if absent := self.inner.missing(ids):
            self.inner.upload(
                packs.build((i, p) for i, p in zip(ids, pieces, strict=True) if i in absent)
            )
        try:
            size = sum(p.size for p in self.inner.locate(hidden.keys()).values())
            outer = (
                Entry(b"chunks", "file", 0o600, 0, size, tuple(sorted(hidden))),
                Entry(b"manifest", "file", 0o600, 0, len(blob), tuple(ids)),
            )
            return self.inner.commit(Manifest(outer, format=2).encode(), parent, note)
        except MissingChunksError as e:
            raise MissingChunksError([hidden.get(c, c) for c in e.chunks]) from e

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        outer = Manifest.decode(self.inner.manifest(snapshot))
        if outer.format != 2:
            raise packs.CorruptError("this snapshot is not encrypted")
        ids = outer.entries[-1].chunks
        places = self.inner.locate(set(ids))
        pieces: dict[bytes, bytes] = {}
        for chunk, p in places.items():
            frame = self.inner.fetch(p.pack, p.start, p.length)
            pieces.update(packs.unpack(frame, {chunk: p}))
        blob = b"".join(pieces[i] for i in ids)
        return packs.decompress(self._open(blob), 1 << 30)

    def snapshots(self) -> list[SnapshotInfo]:
        return self.inner.snapshots()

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
