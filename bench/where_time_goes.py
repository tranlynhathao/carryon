"""Time and peak memory of the client against the real services, for a few settings."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def child(settings: list[str], argv: list[str]) -> None:
    from carryon import cli, client, restore, save

    said = dict(item.split("=") for item in settings)
    if "range" in said:
        restore.RANGE = int(said["range"]) << 20
    if "readers" in said:
        save.READERS = int(said["readers"])
    for name, function in (("fetchers", restore.restore), ("senders", save.save)):
        if name in said:
            function.__wrapped__.__kwdefaults__["workers"] = int(said[name])
    if said.get("trace"):
        import tracemalloc

        tracemalloc.start(1)
        original = client.HttpRemote.fetch
        seen = [0]

        def fetch(self: client.HttpRemote, pack: bytes, start: int, length: int) -> bytes:
            data = original(self, pack, start, length)
            current = tracemalloc.get_traced_memory()[0]
            if current > seen[0] + (20 << 20):
                seen[0] = current
                top = tracemalloc.take_snapshot().statistics("lineno")[:12]
                print(f"--- {current >> 20} MB traced", *top, sep="\n", flush=True)
            return data

        client.HttpRemote.fetch = fetch  # type: ignore[method-assign]
    sys.argv = ["carryon", *argv]
    cli.main()


def main() -> None:
    if sys.argv[1] == "child":
        cut = sys.argv.index("--")
        return child(sys.argv[2:cut], sys.argv[cut + 1 :])
    tree = Path(sys.argv[1])

    def run(settings: list[str], *argv: str) -> None:
        os.sync()
        timed = ["/usr/bin/time", "-f", "  peak %M kB"]
        command = [sys.executable, __file__, "child", *settings, "--", *argv]
        start = time.perf_counter()
        subprocess.run([*timed, *command], check=True, stdout=sys.stdout, stderr=sys.stderr)
        took = time.perf_counter() - start
        print(f"  {argv[0]} {settings}: {took:.2f} s", flush=True)

    for turn, settings in enumerate(
        (["senders=4"], ["senders=2"], ["senders=4", "readers=1"], ["senders=4"])
    ):
        shutil.rmtree(tree / ".carryon", ignore_errors=True)
        os.environ["CARRYON_KEY"] = f"tenant-{turn}"
        subprocess.run([sys.executable, "-m", "carryon.tenant_of_profile"], check=True)
        run(settings, "save", str(tree), "--json")
    for settings in (
        [],
        ["range=4"],
        ["range=2"],
        ["fetchers=4"],
        ["fetchers=4", "range=4"],
        ["fetchers=4", "range=2"],
        ["trace=1"],
    ):
        shutil.rmtree("/tmp/back", ignore_errors=True)
        run(settings, "restore", "@-1", "/tmp/back", "--json")


if __name__ == "__main__":
    main()
