"""An agent in a pod that can be thrown away: one container takes the workspace and restores it,
another saves it after every turn and once more when the pod is told to stop.

The two hold a lease on the workspace. A pod that lost it, say on a node that was cut off and came
back, cannot write over what its successor saved: the service refuses its commits.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from .client import HttpRemote, LeasedError, ServiceError

log = logging.getLogger("carryon")
POLL = 0.2  # seconds between two looks for a turn that ended


def write_token(path: Path, token: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    written = path.with_suffix(".new")
    written.write_text(f"{token}\n")
    written.replace(path)


def read_token(path: Path) -> int | None:
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def take(remote: HttpRemote, holder: str, seconds: int) -> int:
    """Wait until the workspace is this holder's: an earlier one keeps it until its lease ends."""
    waiting = False
    while True:
        try:
            return remote.lease(holder, seconds)
        except LeasedError as e:
            if not waiting:
                log.info("waiting: %s", e)
                waiting = True
        except (ServiceError, httpx.TransportError) as e:
            log.warning("cannot ask for the workspace yet: %s", e)
        time.sleep(1)


class _Lease:
    """Renewed from a thread of its own, so that a long save does not let it run out."""

    def __init__(self, remote: HttpRemote, holder: str, seconds: int, token: int) -> None:
        self.remote, self.holder, self.seconds, self.token = remote, holder, seconds, token
        self.lost, self.done = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._renew, daemon=True)
        self.thread.start()

    def _renew(self) -> None:
        while not self.done.wait(self.seconds / 3):
            try:
                self.remote.lease(self.holder, self.seconds, self.token)
            except LeasedError as e:
                log.error("the lease is lost: %s", e)
                self.lost.set()
                return
            except (ServiceError, httpx.TransportError) as e:
                log.warning("cannot renew the lease yet: %s", e)

    def end(self) -> None:
        self.done.set()
        self.thread.join(timeout=10)
        if not self.lost.is_set():
            with contextlib.suppress(ServiceError, httpx.TransportError):
                self.remote.release(self.holder)


def sidecar(
    remote: HttpRemote,
    holder: str,
    seconds: int,
    fence_file: Path,
    turns: Path,
    save: Callable[[str], None],
) -> int:
    """Call `save` with what the hook wrote to `turns` whenever that changes, and once more when
    told to stop. Returns an exit status: not 0 once the workspace is no longer this holder's."""
    token = read_token(fence_file)
    try:
        token = remote.lease(holder, seconds, token) if token else take(remote, holder, seconds)
    except LeasedError as e:
        log.error("the lease is lost: %s", e)
        return 1
    remote.fence = token
    write_token(fence_file, token)
    lease = _Lease(remote, holder, seconds, token)
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())

    def keep(payload: str, why: str) -> None:
        start = time.perf_counter()
        try:
            save(payload)
        except LeasedError as e:
            log.error("the lease is lost: %s", e)
            lease.lost.set()
        except Exception:  # the next turn gets another try
            log.exception("could not save %s", why)
        else:
            log.info("saved %s in %.2f s", why, time.perf_counter() - start)

    def payload() -> str:
        try:
            return turns.read_text()
        except OSError:
            return ""

    def changed() -> int:
        try:
            return turns.stat().st_mtime_ns
        except OSError:
            return 0

    log.info("holding the workspace %s under token %d", remote.workspace, token)
    seen = changed()
    while not stop.wait(POLL) and not lease.lost.is_set():
        if (now := changed()) != seen:
            seen = now
            keep(payload(), "a turn")
    if not lease.lost.is_set():
        keep(payload(), "what there is, before stopping")
    lease.end()
    return int(lease.lost.is_set())


def is_empty(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            return not any(e.name != ".carryon" for e in entries)
    except FileNotFoundError:
        return True
