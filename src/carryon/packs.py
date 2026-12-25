"""Gathers chunks into packs, so that thousands of small files travel in one request.

A pack is a row of zstd frames. Files compress far better together than alone, and a frame is
small enough that reading one file does not mean fetching the whole pack.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator

import zstandard

from .chunks import LARGEST, digest
from .remote import Pack, Place

FRAME = 256 << 10  # bytes before compression; reading one file means reading its frame
PACK = 16 << 20
LEVEL = 3
LARGEST_FRAME = max(FRAME, LARGEST)  # before compression: a chunk that is larger goes alone
LARGEST_COMPRESSED = LARGEST_FRAME + LARGEST_FRAME // 128 + 1024
LARGEST_PACK = 2 * PACK
_local = threading.local()


class CorruptError(ValueError):
    """Stored data that is not what was saved."""


def compress(data: bytes) -> bytes:
    if not hasattr(_local, "compressor"):  # one per thread: they must not be shared
        _local.compressor = zstandard.ZstdCompressor(level=LEVEL)
    return bytes(_local.compressor.compress(data))


def decompress(data: bytes | bytearray | memoryview, limit: int) -> bytes:
    if not hasattr(_local, "decompressor"):
        _local.decompressor = zstandard.ZstdDecompressor()
    size = zstandard.frame_content_size(data)
    if not 0 <= size <= limit:
        raise CorruptError(f"a frame claims to hold {size} bytes")
    return bytes(_local.decompressor.decompress(data))


def build(chunks: Iterable[tuple[bytes, bytes | memoryview]]) -> Pack:
    """One pack of (id, data) pairs."""
    body, frame = bytearray(), bytearray()
    placed: list[tuple[bytes, int, int, int, int]] = []
    waiting: list[tuple[bytes, int, int]] = []

    def close() -> None:
        packed = compress(bytes(frame))
        placed.extend((i, len(body), len(packed), offset, size) for i, offset, size in waiting)
        body.extend(packed)
        frame.clear()
        waiting.clear()

    for chunk, data in chunks:
        if frame and len(frame) + len(data) > FRAME:
            close()
        waiting.append((chunk, len(frame), len(data)))
        frame.extend(data)
    if waiting:
        close()
    pack = digest(bytes(body))
    return Pack(pack, bytes(body), {i: Place(pack, *where) for i, *where in placed})


def unpack(
    frame: bytes | bytearray | memoryview, chunks: dict[bytes, Place]
) -> Iterator[tuple[bytes, bytes]]:
    """The chunks of one frame, each checked against its id."""
    needed = max(p.offset + p.size for p in chunks.values())
    if needed > LARGEST_FRAME:
        raise CorruptError(f"a chunk is said to end at {needed} bytes of a frame")
    data = decompress(frame, LARGEST_FRAME)
    for chunk, place in chunks.items():
        part = data[place.offset : place.offset + place.size]
        if digest(part) != chunk:
            raise CorruptError(
                f"chunk {chunk.hex()[:12]} is damaged in pack {place.pack.hex()[:12]}"
            )
        yield chunk, part
