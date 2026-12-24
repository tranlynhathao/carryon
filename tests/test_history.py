import os
import sys
from pathlib import Path

import pytest

from carryon import cli
from carryon.remote import Remote
from carryon.workspace import Workspace

from .conftest import Connect
from .memory import MemoryRemote


def work(tmp_path: Path, name: str = "work") -> Path:
    folder = tmp_path / name
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "main.py").write_text("one")
    return folder


def test_every_turn_is_kept_and_can_be_gone_back_to(tmp_path: Path, remote: Remote) -> None:
    ws = Workspace(work(tmp_path), remote)
    first = ws.save("start")
    assert ws.save("nothing happened") == first
    (ws.folder / "src" / "main.py").write_text("two")
    (ws.folder / "new").write_text("x")
    second = ws.save("edit")
    assert ws.diff(first, second) == [("added", b"new"), ("changed", b"src/main.py")]
    ws.restore(first)
    assert (ws.folder / "src" / "main.py").read_text() == "one"
    assert not (ws.folder / "new").exists()
    (ws.folder / "other").write_text("y")
    third = ws.save("another way")
    log = {s.id: (s.parent, s.note) for s in ws.log()}
    assert log == {
        first: ("", "start"),
        second: (first, "edit"),
        third: (first, "another way"),
    }


def test_returning_to_an_earlier_tree_is_a_new_turn(tmp_path: Path, remote: Remote) -> None:
    ws = Workspace(work(tmp_path), remote)
    first = ws.save()
    (ws.folder / "new").write_text("x")
    second = ws.save()
    (ws.folder / "new").unlink()
    third = ws.save()
    assert len({first, second, third}) == 3


@pytest.mark.parametrize("in_place", [False, True])
def test_what_is_ignored_stays_through_a_restore(tmp_path: Path, in_place: bool) -> None:
    ws = Workspace(work(tmp_path), MemoryRemote(), ignore=["node_modules"])
    first = ws.save()
    modules = ws.folder / "src" / "node_modules" / "left-pad"
    modules.mkdir(parents=True)
    (modules / "index.js").write_text("pad")
    (ws.folder / "src" / "main.py").write_text("two")
    ws.restore(first, in_place=in_place)
    assert (ws.folder / "src" / "main.py").read_text() == "one"
    assert (modules / "index.js").read_text() == "pad"


def test_a_turn_that_fails_is_saved_too(tmp_path: Path) -> None:
    ws = Workspace(work(tmp_path), MemoryRemote())

    def fail() -> None:
        with ws.turn("broke"):
            (ws.folder / "half").write_text("done")
            raise RuntimeError

    with pytest.raises(RuntimeError):
        fail()
    assert [s.note for s in ws.log()] == ["broke"]


def test_forks_share_what_is_stored(tmp_path: Path) -> None:
    store = MemoryRemote()
    ws = Workspace(work(tmp_path), store)
    first = ws.save()
    packs = len(store.packs)
    other = Workspace(tmp_path / "other", store)
    ws.fork(first, other)
    assert (other.folder / "src" / "main.py").read_text() == "one"
    assert len(store.packs) == packs
    (other.folder / "src" / "main.py").write_text("another line")
    other.save()
    assert (ws.folder / "src" / "main.py").read_text() == "one"


def test_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, folder = MemoryRemote(), work(tmp_path)
    monkeypatch.setattr(cli, "_service", lambda args: store)
    monkeypatch.delenv("CARRYON_SECRET", raising=False)

    def run(*args: str) -> str:
        monkeypatch.setattr(sys, "argv", ["carryon", *args])
        cli.main()
        return capsys.readouterr().out

    run("save", str(folder), "--note", "start")
    (folder / "new").write_text("x")
    run("save", str(folder), "--note", "edit")
    log = run("log")
    assert "start" in log
    assert "after @1" in log
    assert run("diff", "@1", "@-1") == "A  new\n"
    run("restore", "@1", str(folder), "--overwrite")
    assert not (folder / "new").exists()
    assert run("fork", "@2", "a", "b").count("\n") == 2
    with pytest.raises(SystemExit, match="no snapshot @9"):
        run("restore", "@9", str(folder))


def test_a_fork_is_the_first_turn_of_its_own_workspace(tmp_path: Path, connect: Connect) -> None:
    ws = Workspace(work(tmp_path), connect(workspace="main"))
    first = ws.save()
    other = Workspace(tmp_path / "other", connect(workspace="attempt"))
    forked = ws.fork(first, other)
    assert [(s.id, s.parent) for s in other.log()] == [(forked, first)]
    assert [s.id for s in ws.log()] == [first]
    assert (other.folder / "src" / "main.py").read_text() == "one"


def test_restoring_what_is_there_already_leaves_the_folder_alone(tmp_path: Path) -> None:
    ws = Workspace(work(tmp_path), MemoryRemote())
    os.link(ws.folder / "src" / "main.py", ws.folder / "src" / "again.py")
    first = ws.save()
    ws.restore(first)
    before = ws.folder.stat().st_ino
    done = ws.restore(first)
    assert (done.written, done.files, ws.folder.stat().st_ino) == (0, 2, before)
    (ws.folder / "src" / "main.py").chmod(0o600)
    ws.restore(first)
    assert ws.folder.stat().st_ino != before
