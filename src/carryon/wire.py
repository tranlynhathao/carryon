"""The bodies that client and server exchange, as MessagePack."""

from __future__ import annotations

import msgspec

from .chunks import digest
from .remote import Place


class Upload(msgspec.Struct):
    object: str
    url: str


class NewPack(msgspec.Struct):
    id: bytes
    object: str
    size: int
    places: dict[bytes, Place]


class Located(msgspec.Struct):
    places: dict[bytes, Place]
    urls: dict[bytes, str]
    """Where each pack can be read, for a limited time."""


class Committed(msgspec.Struct):
    snapshot: str


class Problem(msgspec.Struct):
    message: str
    missing: list[bytes] = []


class SnapshotInfo(msgspec.Struct):
    id: str
    files: int
    bytes: int
    created_at: float
    parent: str = ""
    note: str = ""
    pinned: bool = False


CONVERSATIONS = "~conversation"
"""What the name of the workspace of a folder's conversations ends in."""


def snapshot_id(workspace: str, parent: str, manifest: bytes) -> str:
    """The id the service gives a snapshot. A client that holds the manifest can tell whether what
    it got under an id is what was saved under it."""
    return digest(f"{workspace}\0{parent}\0".encode() + manifest).hex()[:32]
