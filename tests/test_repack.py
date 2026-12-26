"""Writing packs again: what is needed stays restorable, whatever happens meanwhile."""

import os
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette

from carryon import catalog as catalog_module
from carryon.check import check
from carryon.client import HttpRemote
from carryon.remote import Remote
from carryon.repack import repack
from carryon.restore import restore
from carryon.save import save
from carryon.sealed import Sealed
from carryon.server import Settings, collect_garbage, create_app

from .conftest import serving
from .test_operate import fresh, work_in  # noqa: F401  (fresh is a fixture)

pytestmark = pytest.mark.skipif(
    not os.environ.get("CARRYON_SERVICES"), reason="needs `make services` and CARRYON_SERVICES=1"
)

NOW = timedelta(0)


class Scene:
    """A service of its own, holding one snapshot of a pack half of which nothing needs."""

    def __init__(self, app: Starlette, url: str, tmp_path: Path, sealed: bool) -> None:
        self.app, self.catalog, self.store = app, app.state.catalog, app.state.store
        self.url, self.tmp = url, tmp_path
        self.secret = os.urandom(32) if sealed else b""
        self.kept = {"stays": os.urandom(200_000), "note": b"text " * 1000}
        work = work_in(tmp_path / "work", goes=os.urandom(600_000), **self.kept)
        remote = self.remote()
        first = save(work, remote).snapshot
        (work / "goes").unlink()
        self.snapshot = save(work, remote).snapshot
        self.service("work").delete(first)

    def service(self, workspace: str) -> HttpRemote:
        return HttpRemote(self.url, "key", workspace)

    def remote(self, workspace: str = "work") -> Remote:
        service = self.service(workspace)
        return Sealed(service, self.secret) if self.secret else service

    def restored(self, name: str, workspace: str = "work", snapshot: str = "") -> dict[str, bytes]:
        folder = self.tmp / name
        restore(folder, self.remote(workspace), snapshot or self.snapshot)
        return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}

    def bytes_stored(self) -> int:
        return sum(size for _, _, _, size in self.catalog.every_pack())

    def sound(self) -> None:
        collect_garbage(self.catalog, self.store, NOW)
        found = check(self.catalog, self.store, data=True)
        assert (found.damaged, found.orphans, found.unneeded) == ([], 0, 0)
        assert self.restored(f"after-{time.monotonic_ns()}") == self.kept


@pytest.fixture(params=[False, True], ids=["plain", "sealed"])
def scene(
    request: pytest.FixtureRequest,
    fresh: Settings,  # noqa: F811
    tmp_path: Path,
) -> Iterator[Scene]:
    app = create_app(fresh, bootstrap_key="key")
    with serving(app) as url:
        yield Scene(app, url, tmp_path, request.param)


def test_a_pack_half_needed_is_written_again(scene: Scene) -> None:
    before = scene.bytes_stored()
    done = repack(scene.catalog, scene.store, NOW, NOW, 0.8)
    assert done.packs >= 1
    assert done.left == 0
    assert scene.bytes_stored() < before - 190_000
    scene.sound()
    assert repack(scene.catalog, scene.store, NOW, NOW, 0.8).packs == 0


def test_the_old_object_stays_for_those_who_are_reading_it(scene: Scene) -> None:
    collect_garbage(scene.catalog, scene.store, NOW)  # what only the deleted snapshot held
    old = {name for _, _, name, _ in scene.catalog.every_pack()}
    assert repack(scene.catalog, scene.store, NOW, timedelta(hours=1), 0.8).packs
    collect_garbage(scene.catalog, scene.store, NOW)
    assert all(scene.store.size(name) is not None for name in old)
    assert check(scene.catalog, scene.store).orphans == 0


@pytest.mark.parametrize("where", ["before the object", "after the object", "mid-transaction"])
def test_a_move_cut_off_leaves_every_snapshot_whole(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    class CutError(Exception):
        pass

    def cut(*_: object) -> Any:
        raise CutError

    with monkeypatch.context() as patch:
        if where == "before the object":
            patch.setattr(scene.store, "write", cut)
        elif where == "after the object":
            patch.setattr(scene.catalog, "move", cut)
        else:  # the chunks point at the new pack already, the old one is still there
            replace = catalog_module._replace

            def and_cut(*args: Any) -> None:
                replace(*args)
                raise CutError

            patch.setattr(catalog_module, "_replace", and_cut)
        with pytest.raises(CutError):
            repack(scene.catalog, scene.store, NOW, NOW, 0.8)
    assert scene.restored("cut-off") == scene.kept
    assert repack(scene.catalog, scene.store, NOW, NOW, 0.8).packs >= 1
    scene.sound()


def test_a_pack_a_save_has_just_asked_about_is_left(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    time.sleep(1.2)
    move = scene.catalog.move
    packs = [pack for _, pack, _, _ in scene.catalog.every_pack()]
    ids = [chunk for pack in packs for chunk, _ in scene.catalog.chunks_of(1, pack)]

    def asked_first(*args: Any) -> Any:
        assert scene.catalog.missing(1, ids) == set()
        return move(*args)

    monkeypatch.setattr(scene.catalog, "move", asked_first)
    done = repack(scene.catalog, scene.store, timedelta(seconds=1), NOW, 0.8)
    assert (done.packs, done.left > 0) == (0, True)
    monkeypatch.undo()
    scene.sound()


def test_a_snapshot_committed_meanwhile_keeps_what_it_needs(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    move = scene.catalog.move
    done_once: list[str] = []
    other = work_in(scene.tmp / "other", **scene.kept)

    def saved_first(*args: Any) -> Any:
        if not done_once:
            done_once.append(save(other, scene.remote("other")).snapshot)
        return move(*args)

    monkeypatch.setattr(scene.catalog, "move", saved_first)
    assert repack(scene.catalog, scene.store, NOW, NOW, 0.8).left > 0
    monkeypatch.undo()
    assert repack(scene.catalog, scene.store, NOW, NOW, 0.8).packs >= 1
    assert scene.restored("theirs", "other", done_once[0]) == scene.kept
    scene.sound()


def test_a_commit_whose_pack_was_moved_looks_again(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = scene.catalog.commit
    moved: list[int] = []
    other = work_in(scene.tmp / "other", **scene.kept)

    def repacked_first(*args: Any, **more: Any) -> None:
        if not moved:
            moved.append(repack(scene.catalog, scene.store, NOW, NOW, 0.8).packs)
        commit(*args, **more)

    monkeypatch.setattr(scene.catalog, "commit", repacked_first)
    snapshot = save(other, scene.remote("other")).snapshot
    assert moved[0] >= 1
    assert scene.restored("theirs", "other", snapshot) == scene.kept
    monkeypatch.undo()
    scene.sound()
