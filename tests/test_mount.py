"""`carryon mount` against a real service, through the kernel."""

import contextlib
import dataclasses
import errno
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from carryon.client import HttpRemote
from carryon.restore import restore
from carryon.save import save
from carryon.server import create_app

from .conftest import SETTINGS, serving
from .test_roundtrip import age, picture

if sys.platform != "linux":
    pytest.skip("carryon mount needs Linux", allow_module_level=True)
if not (os.environ.get("CARRYON_SERVICES") and Path("/dev/fuse").exists()):
    pytest.skip("needs /dev/fuse and the services", allow_module_level=True)
if not hasattr(pytest.importorskip("carryon_native"), "mount"):
    pytest.skip("the extension was built without mount", allow_module_level=True)

BIG = random.Random(1).randbytes(6 << 20)  # several chunks, none like another


class Cable:
    """What lies between the client and the object store, and can be pulled out."""

    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        self.out = False
        self.open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def pull(self) -> None:
        self.out = True
        for end in self.open:
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def _accept(self) -> None:
        while True:
            try:
                near, _ = self.listener.accept()
            except OSError:
                return
            if self.out:
                near.close()
                continue
            host, port = SETTINGS.s3_endpoint.removeprefix("http://").split(":")
            far = socket.create_connection((host, int(port)))
            self.open += [near, far]
            for source, sink in ((near, far), (far, near)):
                threading.Thread(target=self._carry, args=(source, sink), daemon=True).start()

    def _carry(self, source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(1 << 16):
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)


@dataclasses.dataclass
class World:
    work: Path
    mounted: Path
    cache: Path
    env: dict[str, str]
    remote: HttpRemote
    cable: Cable
    snapshot: str = ""
    process: subprocess.Popen[str] | None = None

    def mount(self, *options: str) -> Path:
        command = [sys.executable, "-m", "carryon.cli", "mount", self.snapshot, str(self.mounted)]
        self.process = subprocess.Popen(
            [*command, "--cache", str(self.cache), "--workspace", "work", *options],
            env=self.env,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.process.stderr
        said = self.process.stderr.readline()
        assert " files, " in said, said + self.process.stderr.read()
        # Nothing is to fill up the pipe while the test runs.
        threading.Thread(target=self.process.stderr.read, daemon=True).start()
        return self.mounted

    def unmount(self) -> None:
        if self.process:
            subprocess.run(["fusermount3", "-u", "-z", str(self.mounted)], capture_output=True)
            self.process.wait(30)
            self.process = None

    def missing(self) -> set[str]:
        """Files in the cache whose contents are not all there."""
        tree = self.cache / "tree"
        return {
            str(path.relative_to(tree))
            for path in tree.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and "user.carryon.pending" in os.listxattr(path)
        }


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    if not os.environ.get("CARRYON_SERVICES"):
        pytest.skip("needs the services")
    work = tmp_path / "work"
    (work / "src" / "deep").mkdir(parents=True)
    (work / "src" / "main.py").write_text("print('hello')\n" * 100)
    (work / "src" / "deep" / "notes.txt").write_text("notes\n")
    (work / "big.bin").write_bytes(BIG)
    (work / "empty").write_bytes(b"")
    (work / "read-only").write_text("do not touch\n")
    (work / "read-only").chmod(0o444)
    (work / os.fsdecode(b"name-\xff")).write_text("not text\n")
    with (work / "sparse").open("wb") as file:
        file.truncate(3 << 20)
    os.link(work / "src" / "main.py", work / "src" / "again.py")
    (work / "link").symlink_to("src/main.py")
    age(work)

    cable = Cable()
    app = create_app(dataclasses.replace(SETTINGS, s3_public_endpoint=cable.address))
    key = uuid.uuid4().hex
    app.state.catalog.add_tenant(key)
    with serving(app) as url:
        remote = HttpRemote(url, key, "work")
        keep = {k: v for k, v in os.environ.items() if not k.startswith("CARRYON_")}
        env = keep | {"CARRYON_KEY": key, "CARRYON_SERVER": url}
        made = World(work, tmp_path / "mounted", tmp_path / "cache", env, remote, cable)
        made.snapshot = save(work, remote).snapshot
        try:
            yield made
        finally:
            made.unmount()
            remote.close()
            cable.listener.close()


def test_a_mounted_snapshot_is_the_folder_that_was_saved(world: World) -> None:
    mounted = world.mount("--no-fill")
    assert "big.bin" in world.missing()
    assert picture(mounted) == picture(world.work)  # every byte, mode, time and link
    assert world.missing() == set()
    assert (mounted / "src" / "again.py").stat().st_nlink == 2


def test_an_encrypted_snapshot_mounts_and_saves(world: World, tmp_path: Path) -> None:
    keygen = [sys.executable, "-m", "carryon.cli", "keygen"]
    made = subprocess.run(keygen, env=world.env, capture_output=True, text=True, check=True)
    world.env["CARRYON_SECRET"] = made.stdout.strip()
    world.env["XDG_STATE_HOME"] = str(tmp_path / "state")

    def carryon(*arguments: str) -> str:
        command = [sys.executable, "-m", "carryon.cli", *arguments, "--workspace", "work"]
        done = subprocess.run(command, env=world.env, capture_output=True, text=True, check=True)
        return done.stdout

    shutil.rmtree(world.work / ".carryon")  # the plain save's: this one is another story
    age(world.work)
    world.snapshot = json.loads(carryon("save", str(world.work), "--json"))["snapshot"]
    mounted = world.mount("--no-fill")
    assert picture(mounted) == picture(world.work)
    (mounted / "new.py").write_text("new\n")
    after = json.loads(carryon("save", str(mounted), "--json"))["snapshot"]
    carryon("restore", after, str(tmp_path / "back"))
    assert picture(tmp_path / "back") == picture(mounted)
    # Without the secret there is nothing to show.
    del world.env["CARRYON_SECRET"]
    world.unmount()
    shutil.rmtree(world.cache)
    command = [sys.executable, "-m", "carryon.cli", "mount", after, str(world.mounted)]
    refused = subprocess.run(
        [*command, "--cache", str(world.cache), "--workspace", "work"],
        env=world.env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert refused.returncode != 0
    assert "encrypted" in refused.stderr


def test_only_what_is_read_is_fetched(world: World) -> None:
    mounted = world.mount("--no-fill")
    with (mounted / "big.bin").open("rb", buffering=0) as file:
        file.seek(4 << 20)
        assert file.read(1000) == BIG[4 << 20 :][:1000]
    assert {"big.bin", "src/main.py", "read-only", "sparse"} <= world.missing()
    assert (mounted / "read-only").read_text() == "do not touch\n"
    assert (mounted / "read-only").stat().st_mode & 0o777 == 0o444
    assert "read-only" not in world.missing()


def test_what_is_written_stays_and_is_saved(world: World, tmp_path: Path) -> None:
    mounted = world.mount("--no-fill")
    with (mounted / "big.bin").open("r+b") as file:  # not read before
        file.seek(3 << 20)
        file.write(b"changed in the middle")
    with (mounted / "src" / "main.py").open("a") as file:
        file.write("# more\n")
    (mounted / "src" / "deep" / "notes.txt").rename(mounted / "moved.txt")
    (mounted / "new.py").write_text("new\n")
    (mounted / "empty").unlink()
    time.sleep(0.1)
    done = save(mounted, world.remote)
    # Nothing that was left alone was fetched to find that out.
    assert {"sparse", "read-only"} <= world.missing()
    restore(tmp_path / "back", world.remote, done.snapshot)
    assert picture(tmp_path / "back") == picture(mounted)
    expected = BIG[: 3 << 20] + b"changed in the middle" + BIG[(3 << 20) + 21 :]
    assert (tmp_path / "back" / "big.bin").read_bytes() == expected


def test_without_the_store_a_read_fails_and_gives_nothing(world: World) -> None:
    mounted = world.mount("--no-fill")
    assert (mounted / "src" / "main.py").read_text().startswith("print")
    world.cable.pull()
    with pytest.raises(OSError, match="Input/output") as raised:
        (mounted / "big.bin").read_bytes()
    assert raised.value.errno == errno.EIO
    with pytest.raises(OSError, match="Input/output"):
        shutil.copy(mounted / "big.bin", mounted / "copy")
    assert "big.bin" in world.missing()
    world.cable.out = False
    assert (mounted / "big.bin").read_bytes() == BIG


def test_a_mount_that_is_killed_leaves_nothing_wrong(world: World) -> None:
    mounted = world.mount()
    with (mounted / "big.bin").open("rb", buffering=0) as file:
        file.read(1000)
    assert world.process
    world.process.send_signal(signal.SIGKILL)
    world.process.wait(30)
    world.unmount()  # clears the dead mount
    subprocess.run(["fusermount3", "-u", "-z", str(mounted)], capture_output=True)
    world.mount("--no-fill")
    assert picture(mounted) == picture(world.work)


def test_the_rest_is_fetched_behind_and_the_next_mount_starts_with_what_was_used(
    world: World,
) -> None:
    mounted = world.mount()
    assert (mounted / "src" / "deep" / "notes.txt").read_text() == "notes\n"
    for _ in range(100):
        order = mounted / ".carryon-order"
        if not world.missing() and order.exists():
            break
        time.sleep(0.2)
    assert world.missing() == set()
    assert b"src/deep/notes.txt" in (mounted / ".carryon-order").read_bytes().split(b"\0")


@pytest.mark.parametrize("planted", ["a link", "a folder others may write to"])
def test_a_cache_that_others_could_have_filled_is_not_shown(world: World, planted: str) -> None:
    if planted == "a link":
        elsewhere = world.cache.parent / "elsewhere"
        elsewhere.mkdir()
        world.cache.symlink_to(elsewhere)
    else:
        world.cache.mkdir()
        world.cache.chmod(0o777)
    command = [sys.executable, "-m", "carryon.cli", "mount", world.snapshot, str(world.mounted)]
    done = subprocess.run(
        [*command, "--cache", str(world.cache), "--workspace", "work"],
        env=world.env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode != 0
    assert "not a folder of this user alone" in done.stderr
    assert not any(world.mounted.iterdir())


def test_a_file_that_was_half_written_shows_its_own_time(world: World) -> None:
    """What a mount that was killed between writing a file and putting its time back leaves."""
    mounted = world.mount("--no-fill")
    world.unmount()
    path = world.cache / "tree" / "src" / "main.py"
    was = path.stat().st_mtime_ns
    os.setxattr(path, "user.carryon.mtime", b"%d" % was)
    with path.open("r+b") as file:
        file.write(b"half of it")
    assert path.stat().st_mtime_ns != was
    world.mount("--no-fill")
    assert (mounted / "src" / "main.py").stat().st_mtime_ns == was
    assert picture(mounted) == picture(world.work)
