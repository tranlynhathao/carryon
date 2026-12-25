import contextlib
import itertools
import os
import random
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterator
from pathlib import Path
from typing import Any

import msgspec
import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from carryon import chunks as cutting
from carryon import packs, tree
from carryon.chunks import digest, read_chunks, read_small
from carryon.delta import apply, between
from carryon.index import TICK, Index
from carryon.packs import CorruptError
from carryon.remote import Place, Remote
from carryon.restore import NotEmptyError, SwapError, restore
from carryon.save import WorkspaceChangedError, save
from carryon.tree import Entry, Found, Manifest, TooLargeError, UnsafeManifestError, scan

from .memory import MemoryRemote


def picture(root: Path) -> dict[bytes, tuple[object, ...]]:
    """Everything a snapshot promises to bring back."""
    out: dict[bytes, tuple[object, ...]] = {}
    first: dict[int, bytes] = {}
    for f in scan(root):
        e = f.entry
        path = os.path.join(os.fsencode(root), e.path)
        data = open(path, "rb").read() if e.kind == "file" else e.target  # noqa: SIM115
        same = first.setdefault(f.stamp.inode, e.path) if e.kind == "file" else b""
        out[e.path] = (e.kind, 0 if e.kind == "link" else e.mode, e.mtime_ns, data, same)
    return out


def age(root: Path) -> None:
    """Move everything into the past, as if written well before the save."""
    for f in scan(root):
        path = os.path.join(os.fsencode(root), f.entry.path)
        os.utime(path, ns=(10**18, 10**18), follow_symlinks=False)
    time.sleep(3 * TICK / 1e9)  # that changed the files too, as the file system sees it


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    (root / "src" / "deep").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "src" / "main.py").write_text("print('hello')\n")
    (root / "src" / "deep" / "copy.py").write_text("print('hello')\n")
    (root / "src" / "nothing").touch()
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o750)
    (root / "big.bin").write_bytes(np.random.default_rng(3).bytes(21 << 20))
    (root / "link").symlink_to("src/main.py")
    (root / "broken").symlink_to("/nowhere")
    (root / "src" / "deep").chmod(0o555)
    return root


names = st.text(st.characters(exclude_characters="/\0", exclude_categories=["Cs"]), min_size=1)
trees = st.recursive(
    st.binary(max_size=2000),
    lambda inner: st.dictionaries(names.filter(lambda n: n not in (".", "..")), inner, max_size=5),
    max_leaves=25,
)


def grow(path: Path, tree: object) -> None:
    if isinstance(tree, dict):
        path.mkdir()
        for name, inner in tree.items():
            try:
                grow(path / name, inner)
            except OSError:  # a name this file system refuses, or treats as one it has
                continue
    else:
        assert isinstance(tree, bytes)
        with path.open("xb") as file:
            file.write(tree)


@settings(max_examples=60, deadline=None, suppress_health_check=list(HealthCheck))
@given(tree=st.dictionaries(names, trees, max_size=6))
def test_any_tree_comes_back(tmp_path_factory: pytest.TempPathFactory, tree: object) -> None:
    base, remote = tmp_path_factory.mktemp("any"), MemoryRemote()
    grow(base / "a", tree)
    restore(base / "b", remote, save(base / "a", remote).snapshot)
    assert picture(base / "b") == picture(base / "a")


names_as_bytes = st.one_of(
    st.binary(min_size=1, max_size=12), st.text(min_size=1, max_size=8).map(os.fsencode)
).filter(lambda n: b"/" not in n and b"\0" not in n and n not in (b".", b"..", b".carryon"))
things = st.lists(
    st.tuples(
        st.sampled_from(["file", "folder", "link", "hard"]),
        st.integers(0, 1000),  # which folder it goes into
        names_as_bytes,
        st.binary(max_size=300),
        st.sampled_from([0o400, 0o600, 0o640, 0o755]),
        st.integers(0, 4_000_000_000 * 10**9),
    ),
    max_size=20,
)
Things = list[tuple[str, int, bytes, bytes, int, int]]


def build(root: Path, wanted: Things) -> None:
    """Make what the file system lets us make: it may refuse a name, or a read-only folder."""
    base = os.fsencode(root)
    have = scan(root)
    folders = [base] + [os.path.join(base, f.entry.path) for f in have if f.entry.kind == "folder"]
    files = [os.path.join(base, f.entry.path) for f in have if f.entry.kind == "file"]
    made = []
    for kind, where, name, data, mode, mtime in wanted:
        path = os.path.join(folders[where % len(folders)], name)
        try:
            if kind == "folder":
                os.mkdir(path)
                folders.append(path)
            elif kind == "file":
                with open(path, "xb") as file:
                    file.write(data)
                files.append(path)
            elif kind == "link":
                os.symlink(data.replace(b"\0", b"") or b"x", path)
            elif files:
                os.link(files[where % len(files)], path)
        except OSError:
            continue
        made.append((path, kind, mode, mtime))
    for path, kind, mode, mtime in reversed(made):
        if kind in ("file", "folder"):
            os.chmod(path, mode | 0o500 if kind == "folder" else mode)
        if kind != "hard" and os.path.lexists(path):
            os.utime(path, ns=(mtime, mtime), follow_symlinks=False)


@settings(max_examples=80, deadline=None, suppress_health_check=list(HealthCheck))
@given(first=things, then=things, in_place=st.booleans())
def test_any_workspace_comes_back_also_over_an_earlier_one(
    tmp_path_factory: pytest.TempPathFactory, first: Things, then: Things, in_place: bool
) -> None:
    base, remote = tmp_path_factory.mktemp("any"), MemoryRemote()
    work, back = base / "work", base / "back"
    work.mkdir()
    build(work, first)
    restore(back, remote, save(work, remote).snapshot)
    assert picture(back) == picture(work)
    for found in scan(work)[::3]:
        if found.entry.kind != "folder":
            with contextlib.suppress(OSError):  # its folder may be read-only
                os.unlink(os.path.join(os.fsencode(work), found.entry.path))
    build(work, then)
    restore(back, remote, save(work, remote).snapshot, overwrite=True, in_place=in_place)
    assert picture(back) == picture(work)


def test_everything_comes_back(root: Path, tmp_path: Path, remote: Remote) -> None:
    saved = save(root, remote)
    restore(tmp_path / "back", remote, saved.snapshot)
    assert picture(tmp_path / "back") == picture(root)
    assert stat.S_IMODE((tmp_path / "back" / "run.sh").stat().st_mode) == 0o750


def test_a_second_save_reads_and_sends_only_what_changed(root: Path) -> None:
    remote = MemoryRemote()
    age(root)
    save(root, remote)
    first = set(remote.places)
    (root / "src" / "main.py").write_text("print('bye')\n")
    second = save(root, remote)
    assert (second.read, second.packs, second.sent < 200) == (1, 1, True)
    assert len(set(remote.places) - first) == 1
    third = save(root, remote)
    assert (third.packs, third.sent) == (0, 0)


def test_a_change_that_keeps_size_and_time_is_seen(root: Path) -> None:
    remote = MemoryRemote()
    file = root / "src" / "main.py"
    age(root)
    save(root, remote)
    before = file.stat()
    file.write_text("print('HELLO')\n")
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert save(root, remote).packs == 1


def test_a_file_written_just_before_the_save_is_read_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = MemoryRemote()
    age(root)
    file = root / "src" / "main.py"
    file.write_text("new")
    # The save starts within one tick of the write, however slow this machine is.
    soon = file.stat().st_ctime_ns + TICK // 2
    monkeypatch.setattr("carryon.save.time.time_ns", lambda: soon)
    save(root, remote)
    assert save(root, remote).read == 1


def test_restoring_over_an_old_state_fetches_only_the_difference(
    root: Path, tmp_path: Path, remote: Remote
) -> None:
    back = tmp_path / "back"
    age(root)
    first = save(root, remote).snapshot
    restore(back, remote, first)
    (root / "src" / "main.py").write_text("print('bye')\n")
    (root / "src" / "nothing").unlink()
    (root / "link").unlink()
    (root / "link").mkdir()
    (root / "link" / "inside").write_text("now a folder")
    second = save(root, remote).snapshot
    with pytest.raises(NotEmptyError):
        restore(back, remote, second)
    done = restore(back, remote, second, overwrite=True)
    assert (done.written, done.fetched < 1000) == (2, True)
    assert picture(back) == picture(root)
    restore(back, remote, first, overwrite=True)
    assert (back / "link").is_symlink()


def test_an_interrupted_restore_goes_on_where_it_stopped(root: Path, tmp_path: Path) -> None:
    class Unplugged(MemoryRemote):
        left = 1

        def fetch(self, pack: bytes, start: int, length: int) -> bytes:
            if self.left == 0:
                raise ConnectionError("unplugged")
            self.left -= 1
            return super().fetch(pack, start, length)

    remote, back = Unplugged(), tmp_path / "back"
    snapshot = save(root, remote).snapshot
    with pytest.raises(ConnectionError):
        restore(back, remote, snapshot, workers=1, in_place=True)
    remote.left = 100
    done = restore(back, remote, snapshot, overwrite=True, in_place=True)
    assert 0 < done.written < done.files
    assert picture(back) == picture(root)


class Killed(BaseException):
    pass


def dies(real: Callable[..., object], left: list[int]) -> Callable[..., object]:
    def step(*args: object, **more: object) -> object:
        if left[0] <= 0:
            raise Killed
        left[0] -= 1
        return real(*args, **more)

    return step


def test_a_killed_restore_leaves_the_old_tree_or_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, back, remote = tmp_path / "work", tmp_path / "back", MemoryRemote()
    (work / "dir").mkdir(parents=True)
    (work / "same").write_text("same")
    (work / "dir" / "changed").write_text("one")
    (work / "gone").write_text("x")
    (work / "link").symlink_to("same")
    first, old = save(work, remote).snapshot, picture(work)
    (work / "dir" / "changed").write_text("two")
    (work / "gone").unlink()
    (work / "added").write_text("y")
    (work / "same").chmod(0o600)
    second, new = save(work, remote).snapshot, picture(work)
    restore(back, remote, first)
    steps = [
        "chmod",
        "fchmod",
        "utime",
        "mkdir",
        "link",
        "symlink",
        "unlink",
        "rmdir",
        "rename",
        "write",
        "pwrite",
    ]
    for after in itertools.count():  # die before every change to the file system, one by one
        left = [after]
        with monkeypatch.context() as patch:
            for name in steps:
                patch.setattr(os, name, dies(getattr(os, name), left))
            try:
                restore(back, remote, second, overwrite=True)
                break
            except Killed:
                pass
        assert picture(back) in (old, new), f"a mixture after {after} steps"
        restore(back, remote, first, overwrite=True)
    assert picture(back) == new


def test_a_link_in_place_of_the_staging_folder_is_not_followed(tmp_path: Path) -> None:
    work, back, other = (tmp_path / n for n in ("work", "back", "other"))
    store = MemoryRemote()
    work.mkdir()
    other.mkdir(mode=0o755)
    (tmp_path / ".back.carryon-restore").symlink_to(other)
    with pytest.raises(SwapError):
        restore(back, store, save(work, store).snapshot)
    assert stat.S_IMODE(other.stat().st_mode) == 0o755


def test_two_saves_do_not_overwrite_each_others_index(tmp_path: Path) -> None:
    entered, go = threading.Event(), threading.Event()

    class Slow(MemoryRemote):
        def commit(
            self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b""
        ) -> str:
            if not entered.is_set():
                entered.set()
                go.wait(30)
            return super().commit(manifest)

    work, remote, done = tmp_path / "work", Slow(), list[str]()
    work.mkdir()
    (work / "a").write_text("one")
    older = threading.Thread(target=lambda: save(work, remote))
    older.start()
    assert entered.wait(30)
    (work / "a").write_text("two")
    newer = threading.Thread(target=lambda: done.append(save(work, remote).snapshot))
    newer.start()
    newer.join(3)  # it has to wait for the older one
    go.set()
    older.join()
    newer.join()
    assert Index.load(work).snapshot == done[0]


def test_a_save_covers_every_chunk_it_relies_on(tmp_path: Path) -> None:
    asked, renewed = set[bytes](), list[str]()
    before_commit: set[bytes] = set()

    class Asked(MemoryRemote):
        def missing(self, chunks: Collection[bytes]) -> set[bytes]:
            asked.update(chunks)
            return super().missing(chunks)

        def renew(self, snapshot: str) -> bool:
            renewed.append(snapshot)
            return super().renew(snapshot)

        def commit(
            self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b""
        ) -> str:
            before_commit.clear()
            before_commit.update(asked)  # the store's own check below asks too
            return super().commit(manifest, parent)

    work, remote = tmp_path / "work", Asked()
    work.mkdir()
    (work / "kept").write_text("kept")
    age(work)
    first = save(work, remote).snapshot
    (work / "new").write_text("new")
    asked.clear()
    save(work, remote)
    # What the parent holds is kept by renewing the parent; the rest is asked about.
    assert renewed == [first]
    assert before_commit == {digest(b"new")}


def test_damaged_data_is_refused(root: Path, tmp_path: Path) -> None:
    remote = MemoryRemote()
    snapshot = save(root, remote).snapshot
    # A pack whose frames are intact but hold something else.
    for pack in list(remote.packs):
        chunks = [(c, bytes(p.size)) for c, p in remote.places.items() if p.pack == pack]
        forged = packs.build(chunks)
        remote.packs[pack] = forged.body
        remote.places |= {
            c: type(p)(pack, p.start, p.length, p.offset, p.size) for c, p in forged.places.items()
        }
    with pytest.raises(CorruptError):
        restore(tmp_path / "back", remote, snapshot)


def test_a_store_that_lost_chunks_gets_them_again(root: Path, tmp_path: Path) -> None:
    remote = MemoryRemote()
    age(root)
    save(root, remote)
    remote.places.clear()
    remote.packs.clear()
    restore(tmp_path / "back", remote, save(root, remote).snapshot)
    assert picture(tmp_path / "back") == picture(root)


Meddle = Callable[[Callable[[bytes], None]], None]


@pytest.fixture(params=["python", "extension"])
def on_each_read(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Meddle:
    """Has a function called with the path of each file a save reads, by either reader: after the
    Python one has read it, and before the extension does, which checks it in the same call."""
    extension = request.param == "extension"
    if extension and not cutting.NATIVE_READS:
        pytest.skip("the Rust extension is not installed")
    monkeypatch.setattr(cutting, "NATIVE_READS", extension)

    def hook(then: Callable[[bytes], None]) -> None:
        def one(path: bytes):  # type: ignore[no-untyped-def]
            yield from read_chunks(path)
            then(path)

        def many(paths: list[bytes], stamps: list[tuple[int, int, int, int]]) -> list[Any]:
            for path in paths:
                then(path)
            return read_small(paths, stamps)

        monkeypatch.setattr("carryon.save.read_chunks", one)
        monkeypatch.setattr(cutting, "read_small", many)

    return hook


def test_a_file_that_never_rests_is_reported(root: Path, on_each_read: Meddle) -> None:
    count = iter(range(1000))

    def busy(path: bytes) -> None:
        if path.endswith(b"main.py"):
            (root / "src" / "main.py").write_text(f"line {next(count)}")

    on_each_read(busy)
    with pytest.raises(WorkspaceChangedError):
        save(root, MemoryRemote())


FILE = Entry(b"x", "file", 0o644, 0)


@pytest.mark.parametrize(
    "entries",
    [
        [Entry(b"../out", "file", 0o644, 0)],
        [Entry(b"/etc/passwd", "file", 0o644, 0)],
        [Entry(b"/out", "file", 0o644, 0)],
        [Entry(b"suid", "file", 0o4755, 0)],
        [Entry(b"late", "file", 0o644, 2**63)],
        [Entry(b"a", "link", 0o777, 0, target=b"/etc"), Entry(b"a/passwd", "file", 0o644, 0)],
        [Entry(b"a", "folder", 0o755, 0), Entry(b"a/..", "folder", 0o755, 0)],
        [Entry(b".carryon", "folder", 0o755, 0)],
        [Entry(b"", "file", 0o644, 0)],
        [FILE, FILE],
    ],
)
def test_a_manifest_cannot_reach_outside(tmp_path: Path, entries: list[Entry]) -> None:
    remote = MemoryRemote()
    remote.manifests["bad"] = Manifest(tuple(entries)).encode()
    with pytest.raises(UnsafeManifestError):
        restore(tmp_path / "back", remote, "bad")
    assert not (tmp_path / "back").exists()


def test_ignored_names_are_left_out(root: Path, tmp_path: Path) -> None:
    remote = MemoryRemote()
    restore(tmp_path / "back", remote, save(root, remote, ignore=frozenset({b"src"})).snapshot)
    assert not (tmp_path / "back" / "src").exists()
    assert (tmp_path / "back" / "run.sh").exists()


@pytest.mark.parametrize("in_place", [False, True])
def test_hard_links_stay_links_and_broken_ones_stay_broken(tmp_path: Path, in_place: bool) -> None:
    work, back, remote = tmp_path / "work", tmp_path / "back", MemoryRemote()
    (work / "dir").mkdir(parents=True)
    (work / "a").write_text("one")
    os.link(work / "a", work / "dir" / "b")
    linked = save(work, remote)
    assert linked.files == 2
    restore(back, remote, linked.snapshot)
    assert picture(back) == picture(work)
    assert (back / "a").stat().st_ino == (back / "dir" / "b").stat().st_ino
    times = (work / "a").stat().st_mtime_ns
    (work / "dir" / "b").unlink()
    (work / "dir" / "b").write_text("one")
    os.utime(work / "dir" / "b", ns=(times, times))
    apart = save(work, remote).snapshot
    restore(back, remote, apart, overwrite=True, in_place=in_place)
    assert picture(back) == picture(work)
    assert (back / "a").stat().st_ino != (back / "dir" / "b").stat().st_ino
    restore(back, remote, linked.snapshot, overwrite=True, in_place=in_place)
    assert (back / "a").stat().st_ino == (back / "dir" / "b").stat().st_ino


@pytest.mark.parametrize("at", [0, 17 << 20])
def test_a_sparse_file_comes_back_as_sparse_as_it_was(tmp_path: Path, at: int) -> None:
    work, back, remote = tmp_path / "work", tmp_path / "back", MemoryRemote()
    work.mkdir()
    with (work / "disk.img").open("wb") as file:
        file.truncate(32 << 20)
        file.seek(at)
        file.write(b"data")
    restore(back, remote, save(work, remote).snapshot)
    assert picture(back) == picture(work)
    # How much a file system allocates for a hole is its own affair (APFS fills what lies before
    # a write in the middle), so the measure is the file the snapshot was made from.
    was, now = ((d / "disk.img").stat().st_blocks * 512 for d in (work, back))
    assert now <= was + (1 << 20)
    assert now < 24 << 20


def test_a_snapshot_larger_than_allowed_is_refused(tmp_path: Path) -> None:
    work, back, remote = tmp_path / "work", tmp_path / "back", MemoryRemote()
    work.mkdir()
    (work / "a").write_bytes(bytes(1000))
    (work / "b").write_bytes(bytes(1000))
    snapshot = save(work, remote).snapshot
    with pytest.raises(TooLargeError):
        restore(back, remote, snapshot, max_bytes=1999)
    with pytest.raises(TooLargeError):
        restore(back, remote, snapshot, max_entries=1)
    assert not back.exists()


def test_a_chunk_cannot_claim_more_than_a_frame_holds() -> None:
    frame = packs.compress(bytes(8 << 20))
    with pytest.raises(CorruptError):
        list(packs.unpack(frame, {bytes(32): Place(bytes(32), 0, len(frame), 0, 8 << 20)}))


def test_a_file_that_changes_while_it_is_read_is_read_again(
    root: Path, tmp_path: Path, on_each_read: Meddle
) -> None:
    remote, changed = MemoryRemote(), list[bytes]()

    def once(path: bytes) -> None:
        if path.endswith(b"main.py") and not changed:
            changed.append(path)
            (root / "src" / "main.py").write_text("changed under the reader\n")

    on_each_read(once)
    restore(tmp_path / "back", remote, save(root, remote).snapshot)
    assert changed
    assert picture(tmp_path / "back") == picture(root)


@pytest.mark.parametrize(
    "entry",
    [
        Entry(b"b", "file", 0o644, 0, target=b"/etc/passwd"),
        Entry(b"b", "file", 0o644, 0, target=b"b"),
        Entry(b"b", "file", 0o600, 0, target=b"x"),
        Entry(b"b", "link", 0o644, 0, target=b""),
    ],
)
def test_a_manifest_cannot_link_to_what_it_does_not_hold(tmp_path: Path, entry: Entry) -> None:
    remote = MemoryRemote()
    remote.manifests["bad"] = Manifest((FILE, entry)).encode()
    with pytest.raises(UnsafeManifestError):
        restore(tmp_path / "back", remote, "bad")


def test_a_save_reads_each_new_file_once(tmp_path: Path, on_each_read: Meddle) -> None:
    work, remote, read = tmp_path / "work", MemoryRemote(), list[bytes]()
    work.mkdir()
    for n in range(300):
        (work / f"f{n}").write_text(f"file {n}")
    (work / "large").write_bytes(random.Random(1).randbytes(9 << 20))

    on_each_read(read.append)
    snapshot = save(work, remote).snapshot
    assert len(read) == len(set(read)) == 301
    restore(tmp_path / "back", remote, snapshot)
    assert picture(tmp_path / "back") == picture(work)


def test_a_link_that_takes_a_files_place_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, outside, remote = tmp_path / "work", tmp_path / "outside", MemoryRemote()
    work.mkdir()
    (work / "a").write_text("inside")
    outside.write_text("not part of the workspace")
    swapped = list[bool]()

    def walk_then_swap(root: Path, ignore: frozenset[bytes] = frozenset()) -> Iterator[Found]:
        found = scan(root, ignore)
        if not swapped:
            swapped.append(True)
            (work / "a").unlink()
            (work / "a").symlink_to(outside)
        return iter(found)

    monkeypatch.setattr("carryon.save.walk", walk_then_swap)
    save(work, remote)
    stored = b"".join(packs.decompress(body, 1 << 20) for body in remote.packs.values())
    assert b"not part of the workspace" not in stored


@pytest.mark.parametrize("count", [0, 1, 15, 16, 65535, 65536])
def test_a_manifest_encoded_entry_by_entry_is_the_same_bytes(count: int) -> None:
    entries = tuple(Entry(b"f%06d" % i, "file", 0o644, i, 1, (b"c" * 32,)) for i in range(count))
    assert tree.encode(iter(entries), count) == Manifest(entries).encode()


@settings(max_examples=200, deadline=None)
@given(st.data())
def test_a_difference_of_manifests_gives_back_the_new_one(data: st.DataObject) -> None:
    names = st.sets(st.binary(min_size=1, max_size=3), max_size=12)

    def manifest() -> bytes:
        entries = [
            Entry(name, "file", 0o644, data.draw(st.integers(0, 2)))
            for name in sorted(data.draw(names))
        ]
        return Manifest(tuple(entries)).encode()

    old, new = manifest(), manifest()
    delta = between(old, new)
    assert apply(old, delta) == new
    before = {e.path: e for e in msgspec.msgpack.decode(old, type=Manifest).entries}
    after = {e.path: e for e in msgspec.msgpack.decode(new, type=Manifest).entries}
    assert delta.removed == sorted(before.keys() - after.keys())
    assert delta.changed == [e for path, e in after.items() if before.get(path) != e]


@pytest.mark.parametrize("edit", ["a", "c", "m"])
def test_later_saves_take_what_they_know_from_the_last_in_order(tmp_path: Path, edit: str) -> None:
    """The last index is read side by side with the walk: files that are gone or new between two
    saves must not put it out of step, and other names of a file follow it, read or not."""
    work, remote = tmp_path / "work", MemoryRemote()
    (work / "d").mkdir(parents=True)
    for name in ("a", "c", "d/x", "d-e", "m", "z"):  # "d-e" sorts before "d/x"
        (work / name).write_text(f"first {name}\n" * 50)
    os.link(work / "a", work / "b")  # a name of a file that is read, or known, before it
    os.link(work / "m", work / "n")
    age(work)
    save(work, remote)
    (work / "c").unlink()
    (work / "bb").write_text("between two that were there")
    (work / "d" / "w").write_text("and one in a folder")
    if edit == "c":
        (work / "c").write_text("there again, with other contents")
    else:
        (work / edit).write_text("changed through one of its names")
    time.sleep(3 * TICK / 1e9)  # past the tick in which they were written
    done = save(work, remote)
    assert done.read == 3  # the two that are new and the one edited
    manifest = remote.manifests[done.snapshot]
    assert manifest == Manifest.decode(manifest).encode()
    restore(tmp_path / "back", remote, done.snapshot)
    assert picture(tmp_path / "back") == picture(work)
    assert save(work, remote).read == 0


@pytest.mark.parametrize("in_place", [False, True])
def test_a_link_whose_time_alone_changed(tmp_path: Path, in_place: bool) -> None:
    remote, work, back = MemoryRemote(), tmp_path / "work", tmp_path / "back"
    work.mkdir()
    (work / "link").symlink_to("elsewhere")
    os.utime(work / "link", ns=(1, 1), follow_symlinks=False)
    restore(back, remote, save(work, remote).snapshot, in_place=in_place)
    os.utime(work / "link", ns=(2, 2), follow_symlinks=False)
    restore(back, remote, save(work, remote).snapshot, overwrite=True, in_place=in_place)
    assert (back / "link").lstat().st_mtime_ns == 2
