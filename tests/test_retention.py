import subprocess
from datetime import timedelta
from pathlib import Path

import msgspec
import pytest

from carryon.client import HttpRemote
from carryon.restore import restore
from carryon.retention import doomed, prune
from carryon.save import save
from carryon.sealed import Head, Sealed, TamperedError
from carryon.server import collect_garbage
from carryon.wire import SnapshotInfo

from .conftest import Connect
from .test_agent import BIN, environment, key  # noqa: F401

SECRET = bytes(range(32))


def listed(times: list[float], pinned: tuple[int, ...] = ()) -> list[SnapshotInfo]:
    return [
        SnapshotInfo(str(n), 1, 1, at, pinned=n in pinned) for n, at in enumerate(times)
    ]  # newest first


def test_the_newest_of_each_day_and_the_pinned_are_kept() -> None:
    day = 86_400.0
    noon = 1_800_000_000 - 1_800_000_000 % day + day / 2
    times = [noon, noon - 60, noon - day, noon - day - 60, noon - 2 * day, noon - 9 * day]
    assert doomed(listed(times), 1, 0) == ["1", "2", "3", "4", "5"]
    assert doomed(listed(times), 2, 3) == ["3", "5"]
    assert doomed(listed(times, pinned=(5,)), 1, 0) == ["1", "2", "3", "4"]
    with pytest.raises(ValueError, match="newest"):
        doomed(listed(times), 0, 0)


def turns(folder: Path, remote: HttpRemote | Sealed, count: int, start: int = 0) -> list[str]:
    folder.mkdir(exist_ok=True)
    for n in range(20):
        (folder / f"same-{n}").write_text(f"{n}\n" * 100)
    made = []
    for n in range(start, start + count):
        (folder / "turn").write_text(f"{n}")
        made.append(save(folder, remote, note=f"turn {n}").snapshot)
    return made


def kept_turns(remote: HttpRemote | Sealed, into: Path) -> list[str]:
    """What the file `turn` holds in each snapshot, oldest first."""
    found = []
    for n, one in enumerate(reversed(remote.snapshots())):
        restore(into / str(n), remote, one.id)
        found.append((into / str(n) / "turn").read_text())
    return found


def test_old_turns_go_and_the_rest_come_back(connect: Connect, tmp_path: Path) -> None:
    remote = connect()
    made = turns(tmp_path / "work", remote, 5)
    remote.pin(made[0])
    assert prune(remote, remote, 2, dry_run=True) == [made[2], made[1]]
    assert len(remote.snapshots()) == 5
    assert prune(remote, remote, 2) == [made[2], made[1]]
    assert [s.pinned for s in remote.snapshots()] == [False, False, True]
    assert kept_turns(remote, tmp_path / "kept") == ["0", "3", "4"]


def test_differences_outlive_the_manifest_they_are_told_from(
    connect: Connect, app: object, tmp_path: Path
) -> None:
    remote = connect()
    catalog, store = app.state.catalog, app.state.store  # type: ignore[attr-defined]
    work = tmp_path / "work"
    for n in range(200):  # enough entries for a difference to be worth storing
        (work / f"d{n % 7}").mkdir(parents=True, exist_ok=True)
        (work / f"d{n % 7}" / f"{n}").write_text(f"{n}")
    made = turns(work, remote, 3)
    bases = {s: base for _, s, _, _, _, base in catalog.every_snapshot() if s in made}
    assert not bases[made[0]]
    assert bases[made[1]]
    assert bases[made[1]] == bases[made[2]]

    remote.delete(made[0])  # the whole one: the others still need what it held
    assert bases[made[1]] in catalog.spoken_for()[0]
    collect_garbage(catalog, store, timedelta(0))
    assert kept_turns(remote, tmp_path / "kept") == ["1", "2"]
    remote.delete(made[1])
    remote.delete(made[2])
    assert bases[made[1]] not in catalog.spoken_for()[0]  # gone with the last that needed it


def sealed(connect: Connect, state: Path) -> tuple[HttpRemote, Sealed]:
    service = connect()
    return service, Sealed(service, SECRET, state, "here")


def test_pruning_is_no_tampering_to_another_machine(connect: Connect, tmp_path: Path) -> None:
    service, mine = sealed(connect, tmp_path / "mine")
    work = tmp_path / "work"
    made = turns(work, mine, 4)
    _, early = sealed(connect, tmp_path / "early")
    early.snapshots()  # has seen all four, and then nothing until after both prunings

    assert prune(service, mine, 2) == [made[1], made[0]]
    turns(work, mine, 2, start=4)
    prune(service, mine, 2)
    turns(work, mine, 1, start=6)

    for machine in ("early", "mine", "new"):
        _, other = sealed(connect, tmp_path / machine)
        assert [s.note for s in other.snapshots()][:3] == [
            "turn 6",
            "carryon: older turns removed",
            "turn 5",
        ]
    _, early = sealed(connect, tmp_path / "early")
    restore(tmp_path / "back", early, early.snapshots()[0].id)
    assert (tmp_path / "back" / "turn").read_text() == "6"
    turns(work, early, 1, start=7)  # and it can go on writing


def test_what_was_not_pruned_may_still_not_vanish(connect: Connect, tmp_path: Path) -> None:
    service, mine = sealed(connect, tmp_path / "mine")
    made = turns(tmp_path / "work", mine, 4)
    _, other = sealed(connect, tmp_path / "other")
    other.snapshots()
    prune(service, mine, 3)
    service.delete(made[2])  # not through carryon prune: as the service or a thief would
    with pytest.raises(TamperedError, match="seen before, is gone"):
        other.snapshots()


def test_heads_from_before_pruning_are_read() -> None:
    class Old(msgspec.Struct, array_like=True):
        workspace: str
        parent: str
        previous: str
        number: int
        manifest: bytes

    raw = msgspec.msgpack.encode(Old("w", "", "", 1, b"m" * 32))
    assert msgspec.msgpack.decode(raw, type=Head).dropped == b""


def test_the_command_prunes_and_pins(tmp_path: Path, key: str, url: str) -> None:  # noqa: F811
    env = environment(key, url) | {
        "CARRYON_SECRET": SECRET.hex(),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }

    def carryon(*arguments: str) -> str:
        done = subprocess.run(
            [BIN / "carryon", *arguments], env=env, capture_output=True, text=True, check=True
        )
        return done.stdout

    work = tmp_path / "work"
    work.mkdir()
    for n in range(4):
        (work / "a").write_text(f"{n}")
        carryon("save", str(work), "--note", f"turn {n}")
    carryon("pin", "@1")
    assert carryon("prune", "--keep-last", "1").count("removed") == 2
    log = carryon("log")
    assert "turn 0 (pinned)" in log
    assert "turn 3" in log
    assert "turn 1" not in log
