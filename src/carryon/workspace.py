"""One folder and its history: what an agent runtime needs between turns."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from .remote import Remote
from .restore import Restored, restore
from .save import save
from .tree import Entry, Manifest
from .wire import SnapshotInfo

Change = Literal["added", "removed", "changed"]


class Workspace:
    """A folder saved through `remote`. Names in `ignore` are never saved and stay on restore."""

    def __init__(self, folder: Path | str, remote: Remote, *, ignore: Iterable[str] = ()) -> None:
        self.folder, self.remote = Path(folder), remote
        self.ignore = frozenset(os.fsencode(name) for name in ignore)

    def save(self, note: str = "") -> str:
        return save(self.folder, self.remote, ignore=self.ignore, note=note).snapshot

    def restore(self, snapshot: str, *, in_place: bool = False) -> Restored:
        """Make the folder what it was in `snapshot`. Changes made since are lost."""
        return restore(
            self.folder,
            self.remote,
            snapshot,
            overwrite=True,
            in_place=in_place,
            ignore=self.ignore,
        )

    @contextmanager
    def turn(self, note: str = "") -> Iterator[None]:
        """Save when the block ends, also when it fails: a failed turn is worth looking at."""
        try:
            yield
        finally:
            self.save(note)

    def log(self) -> list[SnapshotInfo]:
        return self.remote.snapshots()

    def diff(self, old: str, new: str) -> list[tuple[Change, bytes]]:
        return diff(self.remote, old, new)

    def fork(self, snapshot: str, into: Workspace) -> str:
        """Start another workspace from `snapshot`. Chunks are shared, so nothing is uploaded."""
        first = fork(self.remote, snapshot, into.remote)
        into.restore(first)
        return first


def diff(remote: Remote, old: str, new: str) -> list[tuple[Change, bytes]]:
    """What differs between two snapshots, by path. A change of time alone is not listed."""

    def read(snapshot: str) -> dict[bytes, Entry]:
        return {e.path: e for e in Manifest.decode(remote.manifest(snapshot)).entries}

    def what(e: Entry) -> tuple[object, ...]:
        return (e.kind, e.mode, e.chunks, e.target)

    before, after = read(old), read(new)
    changes: list[tuple[Change, bytes]] = []
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            changes.append(("added", path))
        elif path not in after:
            changes.append(("removed", path))
        elif what(before[path]) != what(after[path]):
            changes.append(("changed", path))
    return changes


def turn_id(remote: Remote, ref: str) -> str:
    """A snapshot's id from "@3" (the third of this workspace), "@-1" (the newest), or the start
    of an id."""
    oldest_first = [s.id for s in remote.snapshots()][::-1]
    if ref.startswith("@"):
        try:
            number = int(ref[1:])
            return oldest_first[number - 1 if number > 0 else number]
        except (ValueError, IndexError):
            raise LookupError(f"no snapshot {ref} among {len(oldest_first)}") from None
    found = [s for s in oldest_first if s.startswith(ref)]
    if len(found) > 1:
        raise LookupError(f"{ref} could be any of {len(found)} snapshots")
    return found[0] if found else ref  # perhaps of another workspace


def fork(source: Remote, snapshot: str, into: Remote) -> str:
    """Make `snapshot` the first one of the workspace of `into`, and return its id there."""
    return into.commit(source.manifest(snapshot), snapshot, f"fork of {snapshot[:12]}")
