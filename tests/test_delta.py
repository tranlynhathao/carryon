import msgspec
import pytest
from hypothesis import given
from hypothesis import strategies as st

from carryon.chunks import digest
from carryon.delta import StaleBaseError, apply, between
from carryon.tree import Entry, Manifest

trees = st.dictionaries(st.sampled_from([b"a", b"b", b"c", b"d", b"e"]), st.integers(0, 3))


def manifest(files: dict[bytes, int]) -> bytes:
    entries = (Entry(p, "file", 0o644, t, 1, (digest(b"x"),)) for p, t in sorted(files.items()))
    return Manifest(tuple(entries)).encode()


@given(trees, trees)
def test_a_difference_applied_gives_the_manifest_byte_for_byte(
    old: dict[bytes, int], new: dict[bytes, int]
) -> None:
    assert apply(manifest(old), between(manifest(old), manifest(new))) == manifest(new)


def test_a_difference_does_not_apply_to_another_base() -> None:
    delta = between(manifest({b"a": 1}), manifest({b"a": 1, b"b": 1}))
    with pytest.raises(StaleBaseError):
        apply(manifest({b"a": 2}), delta)


def test_a_difference_keeps_the_format_of_the_manifest() -> None:
    old, new = (
        msgspec.structs.replace(Manifest.decode(manifest(files)), format=3).encode()
        for files in ({b"a": 1}, {b"a": 2})
    )
    assert apply(old, between(old, new)) == new
