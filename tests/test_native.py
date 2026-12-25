import os
import random
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from carryon.chunks import LARGEST, SMALLEST, cut, cut_python, read_chunks, read_small
from carryon.tree import Stamp, walk

pytest.importorskip("carryon_native", reason="the Rust extension is not installed")


@settings(max_examples=40, deadline=None, suppress_health_check=list(HealthCheck))
@given(
    size=st.one_of(
        st.integers(0, 3 * LARGEST), st.sampled_from([SMALLEST, SMALLEST + 1, LARGEST + 1])
    ),
    seed=st.integers(0, 2**32),
    letters=st.sampled_from([1, 2, 16, 256]),  # few letters: long runs, and cuts at the limit
    repeat=st.sampled_from([1, 7, 64, 4096]),
)
def test_rust_cuts_where_python_does(size: int, seed: int, letters: int, repeat: int) -> None:
    short = np.random.default_rng(seed).integers(0, letters, size // repeat + 1, np.uint8)
    data = np.repeat(short, repeat)[:size].tobytes()
    assert cut(data) == cut_python(data)


def stamp(path: Path) -> tuple[int, int, int, int]:
    found = Stamp.of(os.lstat(path))
    return found.size, found.mtime_ns, found.ctime_ns, found.inode


def test_files_read_together_give_the_chunks_read_one_by_one(tmp_path: Path) -> None:
    choose = random.Random(3)
    sizes = [0, 1, SMALLEST - 1, SMALLEST, SMALLEST + 1, LARGEST, 3 * LARGEST + 17]
    paths = []
    for at, size in enumerate(sizes * 3):
        path = tmp_path / f"f{at}"
        path.write_bytes(choose.randbytes(size))
        paths.append(path)
    names = [os.fsencode(p) for p in paths]
    read = read_small(names, [stamp(p) for p in paths])
    for name, parts in zip(names, read, strict=True):
        assert parts is not None
        expected = [(chunk, data) for chunk, _, data in read_chunks(name)]
        assert [(chunk, bytes(data)) for chunk, data in parts] == expected


def test_a_file_that_is_not_the_one_that_was_walked_is_not_read(tmp_path: Path) -> None:
    grown, shrunk, gone, linked, same = (tmp_path / n for n in "abcde")
    for path in (grown, shrunk, gone, linked, same):
        path.write_bytes(b"x" * 100)
    stamps = [stamp(p) for p in (grown, shrunk, gone, linked, same)]
    grown.write_bytes(b"x" * 200)
    shrunk.write_bytes(b"x")
    gone.unlink()
    linked.unlink()
    linked.symlink_to(same)
    names = [os.fsencode(p) for p in (grown, shrunk, gone, linked, same)]
    read = read_small(names, stamps)
    assert [parts is None for parts in read] == [True, True, True, True, False]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_file_that_may_not_be_read_is_reported_by_name(tmp_path: Path) -> None:
    hidden = tmp_path / "hidden"
    hidden.write_bytes(b"secret")
    hidden.chmod(0)
    with pytest.raises(PermissionError, match="hidden"):
        read_small([os.fsencode(hidden)], [stamp(hidden)])


def test_a_tree_is_linked_and_removed_by_several_threads(tmp_path: Path) -> None:
    carryon_native = pytest.importorskip("carryon_native")
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "a" / "locked").mkdir(parents=True)
    (old / "b").mkdir()
    names = ["a/one", "a/locked/two", "b/three", "four"]
    for name in names:
        (old / name).write_text(name)
    os.link(old / "four", old / "b" / "also-four")
    (old / "a" / "link").symlink_to("../b")
    for folder in ("a", "a/locked", "b"):
        (new / folder).mkdir(parents=True, exist_ok=True)
    pairs = [(os.fsencode(old / n), os.fsencode(new / n)) for n in names]
    assert carryon_native.link_files(pairs, 3) == [3]  # "four" has another name: not linked
    assert (new / "a" / "one").stat().st_ino == (old / "a" / "one").stat().st_ino
    assert not (new / "four").exists()
    (old / "a" / "locked").chmod(0o500)
    carryon_native.remove_tree(os.fsencode(old), 3)
    assert not old.exists()
    assert (new / "a" / "locked" / "two").read_text() == "a/locked/two"
    (tmp_path / "alias").symlink_to(new)
    with pytest.raises(OSError, match="link"):
        carryon_native.remove_tree(os.fsencode(tmp_path / "alias"), 3)
    assert (new / "b" / "three").exists()


def test_stamps_are_those_of_a_walk(tmp_path: Path) -> None:
    carryon_native = pytest.importorskip("carryon_native")
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "file").write_text("x")
    (tmp_path / "link").symlink_to("folder/file")
    paths = [b"folder/file", b"folder", b"link", b"nothing"]
    found = carryon_native.stamps(os.fsencode(tmp_path), paths, 3)
    walked = {f.entry.path: f.stamp for f in walk(tmp_path)}
    assert Stamp(*found[0]) == walked[b"folder/file"]
    assert found[1:] == [None, None, None]
