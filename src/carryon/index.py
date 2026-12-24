"""What a workspace held when it was last saved, so that unchanged files need not be read."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Concatenate, cast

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


def one_at_a_time[**P, R](
    work: Callable[Concatenate[Path, P], R],
) -> Callable[Concatenate[Path, P], R]:
    """Let one save or restore of a folder run at a time, also across processes."""

    @wraps(work)
    def locked(root: Path, *args: P.args, **more: P.kwargs) -> R:
        real = Path(os.path.realpath(root))
        real.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        try:  # beside the folder, because a restore replaces the folder itself
            fd = os.open(real.parent / f".{real.name}.carryon-lock", flags, 0o600)
        except PermissionError:  # nothing may be made there, so no restore can replace the folder
            (real / os.fsdecode(STATE)).mkdir(exist_ok=True)
            fd = os.open(real / os.fsdecode(STATE) / "lock", flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return work(root, *args, **more)
        finally:
            os.close(fd)

    return cast("Callable[Concatenate[Path, P], R]", locked)
