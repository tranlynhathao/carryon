"""Where snapshots are kept, as seen by a client."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Protocol

import msgspec

if TYPE_CHECKING:
    from .wire import SnapshotInfo


class Place(msgspec.Struct, array_like=True, frozen=True):
    """Where a chunk lies: `size` bytes from `offset` on in a frame, once it is decompressed."""

    pack: bytes
    start: int
    length: int
    offset: int
    size: int


class Pack(msgspec.Struct, frozen=True):
    id: bytes
    body: bytes
    places: dict[bytes, Place]


class MissingChunksError(LookupError):
    """A snapshot names chunks that are not stored."""

    def __init__(self, chunks: Collection[bytes]) -> None:
        super().__init__(f"{len(chunks)} chunks are not stored")
        self.chunks = frozenset(chunks)


class Remote(Protocol):
    workspace: str
    """Whose snapshots these are."""

    def missing(self, chunks: Collection[bytes]) -> set[bytes]:
        """Those of `chunks` that have to be uploaded."""

    def renew(self, snapshot: str) -> bool:
        """Keep what `snapshot` uses from garbage collection, or say that it is gone."""

    def upload(self, pack: Pack) -> None: ...

    def commit(self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b"") -> str:
        """Make a snapshot and return its id, or raise MissingChunksError.

        `base` is the manifest of `parent`, if the caller has it.
        """

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        """`base`, an id and its manifest, may save most of the transfer."""

    def snapshots(self) -> list[SnapshotInfo]:
        """The snapshots of this workspace, the newest first."""

    def locate(self, chunks: Collection[bytes]) -> dict[bytes, Place]: ...

    def fetch(self, pack: bytes, start: int, length: int) -> bytes | bytearray: ...

    def unseal(self, frame: bytes | memoryview) -> bytes | memoryview:
        """A fetched frame as it was packed."""
