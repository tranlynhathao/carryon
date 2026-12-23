"""What a workspace held when it was last saved, so that unchanged files need not be read."""

from __future__ import annotations

import os
from pathlib import Path

import msgspec

from .tree import STATE, Found, Stamp

# A file written in the same tick of the clock as the scan can change again without a new time.
TICK = 20_000_000  # nanoseconds; the coarsest clock of common Linux kernels has 10 ms


class Index(msgspec.Struct):
    snapshot: str = ""
    taken_ns: int = 0
    files: dict[bytes, tuple[Stamp, tuple[bytes, ...]]] = {}

    def chunks(self, found: Found) -> tuple[bytes, ...] | None:
        """The chunks of a file that has not changed since; None when it has to be read."""
        known = self.files.get(found.entry.path)
        if known is None or known[0] != found.stamp:
            return None
        newest = max(found.stamp.mtime_ns, found.stamp.ctime_ns)
        return known[1] if newest < self.taken_ns - TICK else None

    @staticmethod
    def load(root: Path) -> Index:
        try:
            return msgspec.msgpack.decode(_path(root).read_bytes(), type=Index)
        except (FileNotFoundError, msgspec.DecodeError):
            return Index()

    def store(self, root: Path) -> None:
        path = _path(root)
        path.parent.mkdir(exist_ok=True)
        fresh = path.with_suffix(".new")
        fresh.write_bytes(msgspec.msgpack.encode(self))
        fresh.replace(path)


def _path(root: Path) -> Path:
    return root / os.fsdecode(STATE) / "index"


def forget(root: Path) -> None:
    _path(root).unlink(missing_ok=True)
