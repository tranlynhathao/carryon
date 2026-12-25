import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from carryon.chunks import AVERAGE, LARGEST, SMALLEST, cut, digest, gear_hashes, gear_table


def noise(size: int, seed: int = 1) -> bytes:
    return np.random.default_rng(seed).bytes(size)


@given(st.binary(max_size=300))
def test_hashes_equal_the_loop_they_unroll(data: bytes) -> None:
    h, want = 0, []
    for byte in data:
        h = (2 * h + int(gear_table()[byte])) % 2**32
        want.append(h)
    assert gear_hashes(data).tolist() == want


@pytest.mark.parametrize("size", [0, 1, SMALLEST, SMALLEST + 1, LARGEST + 1, 20 << 20])
def test_chunks_cover_the_data_within_the_limits(size: int) -> None:
    ends = cut(noise(size))
    sizes = np.diff([0, *ends]).tolist()
    assert sum(sizes) == size
    assert all(SMALLEST <= s <= LARGEST for s in sizes[:-1])
    assert all(0 < s <= LARGEST for s in sizes)


def test_data_without_a_place_to_cut_is_cut_at_the_limit() -> None:
    assert cut(bytes(2 * LARGEST + 5)) == [LARGEST, 2 * LARGEST, 2 * LARGEST + 5]


def test_an_insertion_changes_only_the_chunks_around_it() -> None:
    old = noise(32 << 20)
    new = old[: 9 << 20] + b"one more line\n" + old[9 << 20 :]

    def ids(data: bytes) -> list[bytes]:
        return [digest(data[a:b]) for a, b in zip([0, *cut(data)], cut(data), strict=False)]

    before, after = ids(old), ids(new)
    assert (32 << 20) / len(before) < 2 * AVERAGE
    assert len(set(after) - set(before)) <= 2
