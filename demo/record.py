"""Records an agent's session, turn by turn, with carryon itself, for the page in this folder.

    uv run python demo/record.py      # writes demo/session.js

The workspace holds carryon's own source, a generated data set and a copy of an installed package.
The store is in memory; what each turn sends is what `save` handed to it.
"""

from __future__ import annotations

import json
import random
import shutil
import tempfile
from collections.abc import Collection
from pathlib import Path

import msgspec

from carryon.chunks import digest
from carryon.delta import between
from carryon.packs import compress
from carryon.remote import MissingChunksError, Pack, Place
from carryon.tree import Manifest
from carryon.wire import SnapshotInfo
from carryon.workspace import Workspace

HERE = Path(__file__).parent


class Store:
    """What all workspaces share."""

    def __init__(self) -> None:
        self.packs: dict[bytes, bytes] = {}
        self.places: dict[bytes, Place] = {}
        self.manifests: dict[str, bytes] = {}
        self.new: dict[bytes, int] = {}  # chunks of the turn being recorded, and their sizes
        self.sent = 0


class Branch:
    """One workspace's view of the store."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.log: list[SnapshotInfo] = []

    def missing(self, chunks: Collection[bytes]) -> set[bytes]:
        return set(chunks) - self.store.places.keys()

    def renew(self, snapshot: str) -> bool:
        return snapshot in self.store.manifests

    def upload(self, pack: Pack) -> None:
        self.store.packs[pack.id] = pack.body
        self.store.places.update(pack.places)
        self.store.new.update((chunk, p.size) for chunk, p in pack.places.items())
        self.store.sent += len(pack.body)

    def commit(self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b"") -> str:
        needed = {c for f in Manifest.decode(manifest).files() for c in f.chunks}
        if lost := self.missing(needed):
            raise MissingChunksError(lost)
        here = any(s.id == parent for s in self.log)  # a fork starts its own history
        if here and self.store.manifests[parent] == manifest:
            return parent
        snapshot = digest(parent.encode() + manifest).hex()[:32]
        self.store.manifests[snapshot] = manifest
        self.log.insert(0, SnapshotInfo(snapshot, 0, 0, 0.0, parent, note))
        return snapshot

    def snapshots(self) -> list[SnapshotInfo]:
        return list(self.log)

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        return self.store.manifests[snapshot]

    def locate(self, chunks: Collection[bytes]) -> dict[bytes, Place]:
        return {c: self.store.places[c] for c in chunks}

    def fetch(self, pack: bytes, start: int, length: int) -> bytes:
        return self.store.packs[pack][start : start + length]

    def unseal(self, frame: bytes | memoryview) -> bytes | memoryview:
        return frame


class Recorder:
    def __init__(self) -> None:
        self.store = Store()
        self.turns: list[dict[str, object]] = []
        self.sizes: list[int] = []
        self.number: dict[bytes, int] = {}

    def turn(self, name: str, workspace: Workspace, note: str) -> str:
        self.store.new, self.store.sent = {}, 0
        snapshot = workspace.save(note)
        manifest = workspace.remote.manifest(snapshot)
        entries = Manifest.decode(manifest)
        parent = workspace.remote.snapshots()[0].parent
        travels = manifest  # the first time whole, afterwards what differs from the parent
        if parent:
            travels = msgspec.msgpack.encode(between(self.store.manifests[parent], manifest))
        for chunk, size in self.store.new.items():
            self.number[chunk] = len(self.sizes)
            self.sizes.append(size)
        whole = b"".join((workspace.folder / e.path.decode()).read_bytes() for e in entries.files())
        self.turns.append(
            {
                "id": snapshot,
                "parent": parent,
                "workspace": name,
                "note": note,
                "sent": self.store.sent,
                "manifest": len(compress(travels)),
                "whole": len(compress(whole)),
                "new": [self.number[c] for c in self.store.new],
                "files": [
                    [e.path.decode(), e.size, [self.number[c] for c in e.chunks]]
                    for e in entries.files()
                ],
            }
        )
        return snapshot


def events(rows: int, seed: int) -> str:
    choose = random.Random(seed)
    kinds = ["open", "read", "write", "close", "retry"]
    return "".join(
        f"{n},{choose.choice(kinds)},{choose.randrange(10**12):012d},{choose.random():.9f}\n"
        for n in range(rows)
    )


def main() -> None:
    record = Recorder()
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch) / "task"
        shutil.copytree(
            HERE.parent / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__")
        )
        (work / "data").mkdir()
        (work / "data" / "events.csv").write_text(events(90_000, 7))
        main_branch = Workspace(work, Branch(record.store))
        record.turn("task", main_branch, "clone the project and its data")

        with (work / "src" / "carryon" / "restore.py").open("a") as file:
            file.write("\n# a fix\n")
        record.turn("task", main_branch, "fix a bug in one file")

        (work / "tests").mkdir()
        (work / "tests" / "test_fix.py").write_text("def test_fix() -> None:\n    assert True\n")
        third = record.turn("task", main_branch, "add a test")

        shutil.copytree(
            Path(msgspec.__file__).parent,
            work / ".deps" / "msgspec",
            ignore=shutil.ignore_patterns("__pycache__", "*.so"),
        )
        record.turn("task", main_branch, "install a dependency")

        data = work / "data" / "events.csv"
        lines = data.read_text().splitlines(keepends=True)
        lines.insert(len(lines) // 2, events(20, 8))
        data.write_text("".join(lines))
        record.turn("task", main_branch, "insert 20 rows into the middle of the data set")

        (work / "src").rename(work / "lib")
        record.turn("task", main_branch, "rename src/ to lib/")

        other = Workspace(Path(scratch) / "other", Branch(record.store))
        main_branch.fork(third, other)
        record.store.new, record.store.sent = {}, 0
        fork_turn = dict(next(t for t in record.turns if t["id"] == third))
        fork_turn |= {
            "id": other.remote.snapshots()[0].id,
            "parent": third,
            "workspace": "attempt-b",
            "note": "fork from turn 3",
            "sent": 0,
            "new": [],
        }
        record.turns.append(fork_turn)
        with (other.folder / "src" / "carryon" / "save.py").open("a") as file:
            file.write("\n# another way to fix it\n")
        record.turn("attempt-b", other, "try another fix")

    session = {"sizes": record.sizes, "turns": record.turns}
    text = "window.SESSION = " + json.dumps(session, separators=(",", ":")) + ";\n"
    (HERE / "session.js").write_text(text)
    for t in record.turns:
        print(f"{t['workspace']:10} {t['sent']:>9} sent  {t['whole']:>9} whole  {t['note']}")


if __name__ == "__main__":
    main()
