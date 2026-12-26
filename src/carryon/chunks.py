"""Cuts data where its content says so, so that an edit changes only the chunks around it."""

from __future__ import annotations

import os
from collections.abc import Iterator
from functools import cache
from typing import TYPE_CHECKING, Protocol

from blake3 import blake3

if TYPE_CHECKING:
    import numpy as np

WINDOW = 32  # bytes; a 32-bit gear hash forgets everything older
SMALLEST = 128 << 10
AVERAGE = 512 << 10
LARGEST = 2 << 20
READ = 4 * LARGEST
BLOCK = 256 << 10  # hashed at a time, so that the arrays stay in the processor's cache

# Every client must cut at the same places, so the table is part of the format.
TABLE = blake3(b"carryon gear table 1").digest(1024)  # 256 little-endian numbers


def mask_for(average: int) -> int:
    """The bits of the hash that are all zero once in `average` bytes, a power of two."""
    return (average - 1) << (32 - average.bit_length() + 1)


MASK = mask_for(AVERAGE)


@cache
def gear_table() -> np.ndarray:
    import numpy as np  # only the reference cut needs it, and it takes memory to load

    return np.frombuffer(TABLE, "<u4")


def digest(data: bytes | memoryview) -> bytes:
    return blake3(data).digest()


def gear_hashes(data: bytes | memoryview) -> np.ndarray:
    """The rolling hash after each byte: h = 2h + GEAR[byte], modulo 2**32.

    The loop is unrolled by doubling: the hash of a window of 2w bytes is the hash of its last w
    bytes plus the hash of the w before them, shifted by w.
    """
    import numpy as np

    hashes: np.ndarray = gear_table()[np.frombuffer(data, np.uint8)]
    width = 1
    while width < WINDOW:
        hashes[width:] = hashes[width:] + (hashes[:-width] << np.uint32(width))
        width *= 2
    return hashes


def _candidates(data: memoryview, mask: int) -> Iterator[int]:
    import numpy as np

    for start in range(0, len(data), BLOCK):
        overlap = min(start, WINDOW - 1)
        hashes = gear_hashes(data[start - overlap : start + BLOCK])[overlap:]
        yield from (np.flatnonzero(hashes & np.uint32(mask) == 0) + start + 1).tolist()


def cut_python(
    data: bytes | memoryview,
    smallest: int = SMALLEST,
    largest: int = LARGEST,
    mask: int = MASK,
) -> list[int]:
    """The ends of the chunks of `data`. Data up to the smallest size is one chunk.

    This is the definition; the extension in native/ does the same, several times faster.
    """
    size, start, ends = len(data), 0, []
    candidates = _candidates(memoryview(data), mask) if size > smallest else iter(())
    for end in candidates:
        while end - start > largest:
            start += largest
            ends.append(start)
        if end - start >= smallest and end < size:
            start = end
            ends.append(start)
    while size - start > largest:
        start += largest
        ends.append(start)
    return [*ends, size] if size else []


try:
    import carryon_native
except ImportError:  # the extension is optional
    NATIVE_READS = False

    cut = cut_python

else:
    NATIVE_READS = hasattr(carryon_native, "read_files")

    def cut(
        data: bytes | memoryview,
        smallest: int = SMALLEST,
        largest: int = LARGEST,
        mask: int = MASK,
    ) -> list[int]:
        ends: list[int] = carryon_native.cut(bytes(data), TABLE, smallest, largest, mask)
        return ends


Chunks = list[tuple[bytes, bytes | memoryview]]  # (id, contents)
THREADS = min(os.cpu_count() or 1, 8)


def read_small(paths: list[bytes], stamps: list[tuple[int, int, int, int]]) -> list[Chunks | None]:
    """The chunks of each of many small files, read by the extension on several threads without
    holding the interpreter; `None` for a file that is no longer as its stamp says (size, mtime,
    ctime, inode)."""
    data, found = carryon_native.read_files(paths, stamps, TABLE, SMALLEST, LARGEST, MASK, THREADS)
    read: list[Chunks | None] = []
    view, start = memoryview(data), 0
    for stamp, parts in zip(stamps, found, strict=True):
        end = start + stamp[0]  # its size
        if parts is None:
            read.append(None)
        else:
            chunks: Chunks = []
            for chunk, length in parts:
                chunks.append((chunk, view[start : start + length]))
                start += length
            read.append(chunks)
        start = end
    return read


class Ids(Protocol):
    """A set of chunk ids."""

    def add(self, chunk: bytes, /) -> None: ...

    def __contains__(self, chunk: bytes, /) -> bool: ...

    def __len__(self) -> int: ...


def no_ids() -> Ids:
    """An empty set of ids, which takes little memory with the extension."""
    if NATIVE_READS:
        found: Ids = carryon_native.Ids()
        return found
    return set[bytes]()


def read_chunks(path: bytes) -> Iterator[tuple[bytes, int, bytes]]:
    """(id, offset, contents) of each chunk of a file, reading a few megabytes at a time.

    A link is not followed: the name may have become one since the folder was scanned.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        # Never ask for much more than is there: allocating a large buffer for every small file
        # costs several times what reading it does.
        expected = os.fstat(fd).st_size + 1
        rest, offset, last = b"", 0, False
        while not last:
            more = os.read(fd, min(READ, expected) if expected > 0 else READ)
            expected -= len(more)
            last = not more
            data, start = rest + more, 0
            for end in cut(data):
                # A cut depends on what follows it, up to the size of the largest chunk.
                if not last and start + LARGEST > len(data):
                    break
                part = data[start:end]
                yield digest(part), offset + start, part
                start = end
            rest, offset = data[start:], offset + start
    finally:
        os.close(fd)
