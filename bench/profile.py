"""Where a restore of a large tree spends its time and memory. A store in files stands in for the
service, so that only the client is measured."""

import cProfile
import os
import pstats
import resource
import subprocess
import sys
import time
from pathlib import Path

import msgspec

from carryon import restore as restoring
from carryon.cli import _keep_memory_small
from carryon.remote import Place
from carryon.save import save

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.memory import MemoryRemote

STATE = Path("/tmp/store")


class Disk(MemoryRemote):
    def fetch(self, pack: bytes, start: int, length: int) -> bytes:
        with open(STATE / pack.hex(), "rb", buffering=0) as file:
            return os.pread(file.fileno(), length, start)


def keep(remote: MemoryRemote, snapshot: str) -> None:
    STATE.mkdir(exist_ok=True)
    for pack, body in remote.packs.items():
        (STATE / pack.hex()).write_bytes(body)
    (STATE / "manifest").write_bytes(remote.manifests[snapshot])
    (STATE / "places").write_bytes(msgspec.msgpack.encode(remote.places))


def child(workers: int, ranged: int, profile: bool) -> None:
    _keep_memory_small()
    remote = Disk()
    remote.places = msgspec.msgpack.decode((STATE / "places").read_bytes(), type=dict[bytes, Place])
    remote.manifests["s"] = (STATE / "manifest").read_bytes()
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    restoring.RANGE = ranged
    profiler = cProfile.Profile()
    if profile:
        profiler.enable()
    start = time.perf_counter()
    done = restoring.restore(Path("/tmp/back"), remote, "s", workers=workers, overwrite=True)
    took = time.perf_counter() - start
    after = resource.getrusage(resource.RUSAGE_SELF)
    print(
        f"workers {workers} range {ranged >> 20} MB: {took:.2f} s, rss {after.ru_maxrss >> 10} MB"
        f" (store itself {before >> 10}), user {after.ru_utime:.1f} system {after.ru_stime:.1f},"
        f" {({k: round(v, 2) for k, v in done.seconds.items()})}",
        flush=True,
    )
    if profile:
        pstats.Stats(profiler).sort_stats("tottime").print_stats(14)


def main() -> None:
    if len(sys.argv) > 2:
        return child(int(sys.argv[1]), int(sys.argv[2]), len(sys.argv) > 3)
    remote = MemoryRemote()
    keep(remote, save(Path(sys.argv[1]), remote).snapshot)

    def run(workers: int, ranged: int = 8 << 20, *more: str) -> None:
        subprocess.run(["rm", "-rf", "/tmp/back"], check=True)
        os.sync()
        subprocess.run([sys.executable, __file__, str(workers), str(ranged), *more], check=True)

    for workers in (1, 2, 4, 8, 16):
        run(workers)
    run(4, 2 << 20)
    run(1, 8 << 20, "profile")
    for _ in range(2):  # over itself: nothing to change, then one file
        subprocess.run([sys.executable, __file__, "8", str(8 << 20)], check=True)
    Path("/tmp/back/Makefile").write_text("changed")
    subprocess.run([sys.executable, __file__, "1", str(8 << 20), "profile"], check=True)


if __name__ == "__main__":
    main()
