"""Records what `carryon mount` fetches as commands are run in a mounted snapshot, for the page in
this folder: the folder that record.py ends with, on one more machine. Linux with FUSE.

    uv run python demo/record_mount.py      # writes demo/mount.js

The mount is real; the store is in memory, and fetching in the background is off, so that only
what the commands ask for arrives.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from record import HERE, Branch, Recorder, story

from carryon.mount import PENDING, mount
from carryon.workspace import Workspace

COMMANDS = [
    "find . -type f -not -path './.carryon/*' | wc -l",
    "head -n 1 data/events.csv",
    "grep -n 'def save' lib/carryon/save.py",
    "PYTHONPATH=lib python -c 'import carryon.restore; print(carryon.restore.__name__)'",
    "echo '# one more fix' >> lib/carryon/cli.py",
]


class Counting(Branch):
    fetched = 0

    def fetch(self, pack: bytes, start: int, length: int) -> bytes:
        self.fetched += length
        return super().fetch(pack, start, length)


def main() -> None:
    record = Recorder()
    with tempfile.TemporaryDirectory() as scratch:
        story(record, Path(scratch))
        last = str(record.turns[-1]["id"])
        remote = Counting(record.store)
        folder, cache = Path(scratch) / "c" / "task", Path(scratch) / "c" / "cache"
        folder.parent.mkdir()
        ready = threading.Event()
        start = time.perf_counter()
        shown = threading.Thread(
            target=mount,
            args=(folder, remote, last),
            kwargs={"cache": cache, "fill": False, "ready": lambda count, size: ready.set()},
        )
        shown.start()
        if not ready.wait(30):
            raise SystemExit("not mounted")
        seconds = time.perf_counter() - start
        files: dict[str, int] = {
            str(path.relative_to(cache / "tree")): path.stat().st_size
            for path in (cache / "tree").rglob("*")
            if path.is_file() and ".carryon" not in str(path.relative_to(cache / "tree"))
        }
        names = sorted(files)

        def here() -> list[int]:
            """The files whose contents have all arrived, but the empty ones."""
            return [
                number
                for number, name in enumerate(names)
                if files[name] and PENDING not in os.listxattr(cache / "tree" / name)
            ]

        def arriving() -> list[int]:
            missing = {n for n, name in enumerate(names) if files[name]} - set(here())
            return [n for n in missing if (cache / "tree" / names[n]).stat().st_blocks]

        steps: list[dict[str, object]] = []

        def step(command: str, said: str) -> None:
            steps.append(
                {
                    "command": command,
                    "said": said,
                    "fetched": remote.fetched,
                    "whole": here(),
                    "part": arriving(),
                }
            )
            print(f"{remote.fetched:>9} fetched  {len(steps[-1]['whole']):>3} files  {command}")

        try:
            step("carryon mount @-1 task", f"{len(files)} files at task in {seconds:.1f} s")
            env = os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}
            for command in COMMANDS:
                done = subprocess.run(
                    command, shell=True, cwd=folder, env=env, capture_output=True, text=True
                )
                if done.returncode:
                    raise SystemExit(f"{command}: {done.stderr}")
                step(command, done.stdout.strip()[:80])
            record.store.sent = 0
            saved = Workspace(folder, remote).save("one more fix, on a mounted folder")
            sent = record.store.sent
            step("carryon save task", f"{sent} bytes of packs sent, as {saved[:8]}")
        finally:
            subprocess.run(["fusermount3", "-u", "-z", str(folder)], check=False)
            shown.join(30)
    session = {"files": [[name, files[name]] for name in names], "steps": steps}
    text = "window.MOUNT = " + json.dumps(session, separators=(",", ":")) + ";\n"
    (HERE / "mount.js").write_text(text)


if __name__ == "__main__":
    sys.exit(main())
