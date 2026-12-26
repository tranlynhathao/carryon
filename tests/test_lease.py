import json
import signal
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from carryon.client import LeasedError
from carryon.conversation import workspace_for
from carryon.restore import restore
from carryon.save import save

from .conftest import Connect
from .test_agent import BIN, environment, key  # noqa: F401


def changed(folder: Path, text: str) -> None:
    folder.mkdir(exist_ok=True)
    (folder / "a").write_text(text)


def test_one_writer_at_a_time(connect: Connect, tmp_path: Path) -> None:
    first, second, stranger = connect(), connect(), connect()
    work = tmp_path / "work"
    token = first.lease("first", 30)
    with pytest.raises(LeasedError, match="held by first"):
        second.lease("second", 30)
    assert first.lease("first", 30, token) == token
    changed(work, "one")
    with pytest.raises(LeasedError, match="held by first"):
        save(work, stranger)  # no lease, no writing while another holds it
    first.fence = token
    one = save(work, first).snapshot

    first.release("first")
    taken = second.lease("second", 30)
    assert taken > token
    second.fence = taken
    changed(work, "two")
    two = save(work, second).snapshot
    changed(work, "written by the one that was cut off")
    with pytest.raises(LeasedError, match="taken over"):
        save(work, first)
    with pytest.raises(LeasedError):
        first.lease("first", 30, token)
    assert [s.id for s in second.snapshots()] == [two, one]

    conversations = connect(workspace=workspace_for("work"))
    conversations.fence = token
    changed(tmp_path / "talk", "stale")
    with pytest.raises(LeasedError):
        save(tmp_path / "talk", conversations)


def test_a_lease_that_runs_out_is_anyones(connect: Connect, tmp_path: Path) -> None:
    first, second = connect(), connect()
    token = first.lease("first", 1)
    time.sleep(1.2)
    assert second.lease("second", 30) == token + 1
    with pytest.raises(LeasedError):
        first.lease("first", 30, token)


def test_a_pod_and_the_one_after_it(tmp_path: Path, key: str, url: str, connect: Connect) -> None:  # noqa: F811
    name = f"pod-{uuid.uuid4().hex}"

    def environment_of(pod: str) -> dict[str, str]:
        return environment(key, url) | {
            "CARRYON_WORKSPACE": name,
            "XDG_STATE_HOME": str(tmp_path / pod / "state"),
        }

    def take(pod: str) -> None:
        folder, fence = tmp_path / pod / "project", tmp_path / pod / "fence"
        command = [str(BIN / "carryon"), "resume", str(folder), "--or-new"]
        command += ["--holder", pod, "--fence-file", str(fence), "--lease-seconds", "3"]
        subprocess.run(command, env=environment_of(pod), check=True, timeout=60)

    def sidecar(pod: str) -> subprocess.Popen[str]:
        root = tmp_path / pod
        command = [str(BIN / "carryon"), "sidecar", str(root / "project"), "--holder", pod]
        command += ["--turns", str(root / "turn.json"), "--fence-file", str(root / "fence")]
        command += ["--lease-seconds", "3"]
        running = subprocess.Popen(
            command, env=environment_of(pod), stderr=subprocess.PIPE, text=True
        )
        assert running.stderr
        while "holding the workspace" not in running.stderr.readline():
            assert running.poll() is None
        return running

    def turn(pod: str, note: str) -> None:
        payload = json.dumps({"last_assistant_message": note})
        (tmp_path / pod / "turn.json").write_text(payload)

    def notes() -> list[str]:
        remote = connect(key, name)
        return [s.note for s in remote.snapshots()]

    def until(found: object) -> None:
        deadline = time.monotonic() + 30
        while not found():  # type: ignore[operator]
            assert time.monotonic() < deadline
            time.sleep(0.1)

    take("one")
    (tmp_path / "one" / "project" / "a").write_text("first turn")
    old = sidecar("one")
    turn("one", "did the first")
    until(lambda: notes() == ["did the first"])
    (tmp_path / "one" / "project" / "b").write_text("half of the second")
    old.send_signal(signal.SIGTERM)
    assert old.wait(30) == 0
    assert len(notes()) == 2  # what was there when it was told to stop

    take("two")
    assert (tmp_path / "two" / "project" / "b").read_text() == "half of the second"
    new = sidecar("two")
    # The first comes back, as if its node had only been cut off: it may not write.
    (tmp_path / "one" / "project" / "a").write_text("stale")
    back = subprocess.run(
        [str(BIN / "carryon"), "save", str(tmp_path / "one" / "project")],
        env=environment_of("one") | {"CARRYON_FENCE_FILE": str(tmp_path / "one" / "fence")},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert back.returncode != 0
    assert "taken over" in back.stderr
    new.send_signal(signal.SIGTERM)
    assert new.wait(30) == 0
    remote = connect(key, name)
    out = tmp_path / "out"
    restore(out, remote, remote.snapshots()[0].id)
    assert (out / "a").read_text() == "first turn"
