"""Which snapshots to keep, so that a workspace does not grow for ever."""

from __future__ import annotations

import time

from .client import HttpRemote
from .remote import Remote
from .sealed import PRUNED, Sealed
from .wire import SnapshotInfo


def doomed(snapshots: list[SnapshotInfo], last: int, daily: int) -> list[str]:
    """Of the snapshots, newest first, those that are not among the `last` newest, nor the newest
    of one of the last `daily` days that saw a save, nor pinned."""
    if last < 1:
        raise ValueError("the newest snapshot is always kept")
    turns = [s for s in snapshots if s.note != PRUNED]
    kept = {s.id for s in turns[:last]} | {s.id for s in turns if s.pinned}
    days: set[str] = set()
    for s in turns:
        day = time.strftime("%Y-%m-%d", time.localtime(s.created_at))
        if day not in days and len(days) < daily:
            days.add(day)
            kept.add(s.id)
    return [s.id for s in turns if s.id not in kept]


def prune(
    service: HttpRemote, remote: Remote, last: int, daily: int = 0, *, dry_run: bool = False
) -> list[str]:
    """Delete what `doomed` names in the workspace of `remote`, which is `service` itself or the
    encryption around it. Returns the ids of the turns that go."""
    listed = remote.snapshots()
    gone = doomed(listed, last, daily)
    if not gone or dry_run:
        return gone
    drop = list(gone)
    if isinstance(remote, Sealed):
        # Said in the chain before it is done, so that no machine takes it for tampering.
        drop += [s.id for s in listed if s.note == PRUNED]
        remote.drop(drop)
    for snapshot in drop:
        service.delete(snapshot)
        if isinstance(remote, Sealed):
            remote.forget(snapshot)
    return gone
