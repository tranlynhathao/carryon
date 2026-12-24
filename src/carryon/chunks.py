"""Cuts data where its content says so, so that an edit changes only the chunks around it."""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
from blake3 import blake3

WINDOW = 32  # bytes; a 32-bit gear hash forgets everything older
SMALLEST = 128 << 10
AVERAGE = 512 << 10
LARGEST = 2 << 20
READ = 4 * LARGEST
BLOCK = 256 << 10  # hashed at a time, so that the arrays stay in the processor's cache

# Every client must cut at the same places, so the table is part of the format.
GEAR = np.frombuffer(blake3(b"carryon gear table 1").digest(1024), "<u4")
MASK = np.uint32((AVERAGE - 1) << (32 - AVERAGE.bit_length() + 1))


def digest(data: bytes | memoryview) -> bytes:
    return blake3(data).digest()


def gear_hashes(data: bytes | memoryview) -> np.ndarray:
    """The rolling hash after each byte: h = 2h + GEAR[byte], modulo 2**32.

    The loop is unrolled by doubling: the hash of a window of 2w bytes is the hash of its last w
    bytes plus the hash of the w before them, shifted by w.
    """
    hashes = GEAR[np.frombuffer(data, np.uint8)]
    width = 1
    while width < WINDOW:
        hashes[width:] = hashes[width:] + (hashes[:-width] << np.uint32(width))
        width *= 2
    return hashes


def _candidates(data: memoryview) -> Iterator[int]:
    for start in range(0, len(data), BLOCK):
        overlap = min(start, WINDOW - 1)
        hashes = gear_hashes(data[start - overlap : start + BLOCK])[overlap:]
        yield from (np.flatnonzero(hashes & MASK == 0) + start + 1).tolist()


def cut_python(data: bytes | memoryview) -> list[int]:
    """The ends of the chunks of `data`. Data up to the smallest size is one chunk.

    This is the definition; the extension in native/ does the same, several times faster.
    """
    size, start, ends = len(data), 0, []
    candidates = _candidates(memoryview(data)) if size > SMALLEST else iter(())
    for end in candidates:
        while end - start > LARGEST:
            start += LARGEST
            ends.append(start)
        if end - start >= SMALLEST and end < size:
            start = end
            ends.append(start)
    while size - start > LARGEST:
        start += LARGEST
        ends.append(start)
    return [*ends, size] if size else []


try:
    import carryon_native
except ImportError:  # the extension is optional

    def cut(data: bytes | memoryview) -> list[int]:
        return cut_python(data)

else:
    _TABLE = GEAR.astype("<u4").tobytes()

    def cut(data: bytes | memoryview) -> list[int]:
        ends: list[int] = carryon_native.cut(bytes(data), _TABLE, SMALLEST, LARGEST, int(MASK))
        return ends


def read_chunks(path: bytes) -> Iterator[tuple[bytes, int, int]]:
    """(id, offset, size) of each chunk of a file, reading a few megabytes at a time."""
    with open(path, "rb", buffering=0) as file:
        rest, offset, last = b"", 0, False
        while not last:
            more = file.read(READ)
            last = not more
            data, start = rest + more, 0
            for end in cut(data):
                # A cut depends on what follows it, up to the size of the largest chunk.
                if not last and start + LARGEST > len(data):
                    break
                yield digest(data[start:end]), offset + start, end - start
                start = end
            rest, offset = data[start:], offset + start
