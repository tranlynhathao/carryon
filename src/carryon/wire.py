"""The bodies that client and server exchange, as MessagePack."""

from __future__ import annotations

import msgspec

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
