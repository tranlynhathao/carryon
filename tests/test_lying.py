"""A service and a store that answer with something other than what was saved."""

import os
from pathlib import Path

import pytest

from carryon.restore import restore
from carryon.save import save
from carryon.sealed import Sealed, TamperedError
from carryon.wire import SnapshotInfo
from carryon.workspace import turn_id

from .memory import MemoryRemote

SECRET = os.urandom(32)


def turns(work: Path, sealed: Sealed, *texts: str) -> list[str]:
    work.mkdir(exist_ok=True)
    made = []
    for text in texts:
        (work / "file").write_text(text)
        made.append(save(work, sealed).snapshot)
    return made


class Seeing:
    """A store, and clients of it that do or do not remember what they have seen."""

    def __init__(self, tmp_path: Path) -> None:
        self.store, self.tmp = MemoryRemote("w"), tmp_path
        self.one, self.two, self.three = turns(tmp_path / "work", self.client(), "1", "22", "333")

    def client(self, memory: str = "here") -> Sealed:
        return Sealed(self.store, SECRET, self.tmp / "state" / memory)

    def ids(self) -> list[str]:
        return [s.id for s in self.store.log]


@pytest.fixture
def seeing(tmp_path: Path) -> Seeing:
    return Seeing(tmp_path)


def test_an_honest_service_is_believed(seeing: Seeing, tmp_path: Path) -> None:
    here, other = seeing.client(), seeing.client("other")
    assert [s.id for s in here.snapshots()] == [seeing.three, seeing.two, seeing.one]
    other.snapshots()
    # Back to an old one and on from there: a branch, which is no lie.
    restore(tmp_path / "old", other, seeing.one)
    branch = turns(tmp_path / "old", other, "4444", "55555")[-1]
    assert here.snapshots()[0].id == branch
    assert seeing.client("fresh").snapshots()[0].id == branch


def test_another_snapshot_under_the_name_of_one(seeing: Seeing, tmp_path: Path) -> None:
    seeing.store.manifests[seeing.three] = seeing.store.manifests[seeing.one]
    for client in (seeing.client(), seeing.client("fresh")):
        with pytest.raises(TamperedError, match="not saved under it"):
            restore(tmp_path / "back", client, seeing.three)
        assert not (tmp_path / "back").exists()


def test_a_snapshot_of_another_workspace(seeing: Seeing, tmp_path: Path) -> None:
    elsewhere = MemoryRemote("v")
    elsewhere.packs, elsewhere.places = seeing.store.packs, seeing.store.places
    theirs = turns(tmp_path / "v", Sealed(elsewhere, SECRET), "not yours")[0]
    seeing.store.manifests[theirs] = elsewhere.manifests[theirs]
    seeing.store.log.insert(0, elsewhere.log[0])
    for client in (seeing.client(), seeing.client("fresh")):
        with pytest.raises(TamperedError, match="not saved"):
            turn_id(client, "@-1")


def test_a_parent_that_is_not_its_own(seeing: Seeing) -> None:
    seeing.store.log[0].parent = seeing.one
    with pytest.raises(TamperedError, match="not saved"):
        seeing.client("fresh").snapshots()


@pytest.mark.parametrize(("gone", "name"), [(0, "newest"), (1, "middle"), (2, "oldest")])
def test_a_hidden_snapshot(seeing: Seeing, gone: int, name: str) -> None:
    del seeing.store.log[gone]
    with pytest.raises(TamperedError, match="seen before, is gone"):
        seeing.client().snapshots()


def test_snapshots_in_another_order(seeing: Seeing) -> None:
    seeing.store.log.reverse()
    with pytest.raises(TamperedError, match="changed places"):
        seeing.client().snapshots()


def test_a_link_cut_out_of_what_is_new(seeing: Seeing, tmp_path: Path) -> None:
    other = seeing.client("other")
    other.snapshots()
    four, _ = turns(tmp_path / "work", seeing.client(), "4444", "55555")
    seeing.store.log = [s for s in seeing.store.log if s.id != four]
    with pytest.raises(TamperedError, match="is cut"):
        other.snapshots()


def test_saving_looks_at_the_list_first(seeing: Seeing, tmp_path: Path) -> None:
    del seeing.store.log[0]
    with pytest.raises(TamperedError, match="is gone"):
        turns(tmp_path / "work", seeing.client(), "4444")


def test_what_a_machine_without_memory_cannot_know(seeing: Seeing, tmp_path: Path) -> None:
    del seeing.store.log[0]
    fresh = seeing.client("fresh")
    restore(tmp_path / "back", fresh, turn_id(fresh, "@-1"))
    assert (tmp_path / "back" / "file").read_text() == "22"  # the newest is kept from it


def test_a_deletion_of_ones_own_is_not_a_lie(seeing: Seeing) -> None:
    here = seeing.client()
    del seeing.store.log[0]
    here.forget(seeing.three)
    assert [s.id for s in here.snapshots()] == [seeing.two, seeing.one]


def test_a_new_snapshot_that_cannot_be_opened(seeing: Seeing) -> None:
    held_back = SnapshotInfo("0" * 32, 1, 0, 0.0, seeing.three)
    seeing.store.log.insert(0, held_back)  # listed, and never given
    for _ in range(2):  # and not remembered as if it had been looked at
        with pytest.raises(KeyError):
            seeing.client().snapshots()


def test_a_new_snapshot_without_the_secret(seeing: Seeing, tmp_path: Path) -> None:
    (tmp_path / "work" / "file").write_text("in the clear")
    save(tmp_path / "work", seeing.store)
    with pytest.raises(TamperedError, match="without the secret"):
        seeing.client().snapshots()


def test_turning_the_secret_on_keeps_the_history(tmp_path: Path) -> None:
    store, work = MemoryRemote("w"), tmp_path / "work"
    work.mkdir()
    (work / "file").write_text("in the clear")
    plain = save(work, store).snapshot
    sealed = Sealed(store, SECRET, tmp_path / "state")
    first, second = turns(work, sealed, "sealed", "and again")
    assert [s.id for s in sealed.snapshots()] == [second, first, plain]
