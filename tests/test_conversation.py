import json
import os
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from carryon import conversation
from carryon.conversation import ConversationError, Talk
from carryon.restore import restore
from carryon.sealed import Sealed

from .memory import MemoryRemote
from .test_agent import BIN, environment, key  # noqa: F401

SECRET = bytes(range(32))
SESSION = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
LOGIN = "login-token-that-must-never-leave"


def made(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Both agents' folders, with a login file in each."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)
    made(tmp_path / "claude" / ".credentials.json", json.dumps({"token": LOGIN}))
    made(tmp_path / "codex" / "auth.json", json.dumps({"token": LOGIN}))
    return tmp_path


def claude_transcript(homes: Path, session: str = SESSION, text: str = "said") -> Path:
    path = homes / "claude" / "projects" / "-work-project" / f"{session}.jsonl"
    return made(path, json.dumps({"type": "user", "text": text}) + "\n")


def codex_transcript(homes: Path, session: str = SESSION) -> Path:
    name = f"rollout-2026-12-26T09-00-00-{session}.jsonl"
    path = homes / "codex" / "sessions" / "2026" / "12" / "26" / name
    return made(path, json.dumps({"type": "session_meta"}) + "\n")


def payload(path: Path | str, session: str = SESSION) -> str:
    return json.dumps({"session_id": session, "transcript_path": str(path)})


def test_the_transcript_of_the_session_is_found(homes: Path) -> None:
    for agent, path in (("claude", claude_transcript(homes)), ("codex", codex_transcript(homes))):
        talk, found = conversation.current(payload(path), homes)
        assert (talk.agent, talk.session, found) == (agent, SESSION, path)


def test_nothing_but_that_transcript_is_taken(homes: Path) -> None:
    mine = claude_transcript(homes)
    projects = mine.parent.parent
    login = homes / "claude" / ".credentials.json"
    linked = mine.parent / f"{OTHER}.jsonl"
    linked.symlink_to(login)
    third = OTHER.replace("9", "8")
    os.link(login, mine.parent / f"{third}.jsonl")
    elsewhere = made(homes / "elsewhere" / f"{SESSION}.jsonl", "{}\n")
    refused = [
        (login, SESSION),
        (homes / "codex" / "auth.json", SESSION),
        (projects / "-work-project" / ".." / ".." / ".credentials.json", SESSION),
        (linked, OTHER),
        (mine.parent / f"{third}.jsonl", third),  # the login file under another name
        (claude_transcript(homes, OTHER.replace("9", "7")), SESSION),  # another session's
        (elsewhere, SESSION),
        (made(projects / f"{SESSION}.jsonl", "{}\n"), SESSION),  # not in a project
        (made(projects / "-p" / "deep" / f"{SESSION}.jsonl", "{}\n"), SESSION),
        (mine, "../../x"),
        (homes / "claude" / "projects" / "gone" / f"{SESSION}.jsonl", SESSION),
    ]
    for path, session in refused:
        with pytest.raises(ConversationError):
            conversation.current(payload(path, session), homes)
    for said in ("", "{}", json.dumps({"session_id": SESSION, "transcript_path": None})):
        with pytest.raises(ConversationError):
            conversation.current(said, homes)


def test_it_is_only_saved_sealed_and_holds_the_transcript_alone(homes: Path) -> None:
    path = claude_transcript(homes, text="the-password-is-hunter2")
    claude_transcript(homes, OTHER, text="another-session")
    talk, _ = conversation.current(payload(path), homes)
    store = MemoryRemote("w~conversation")
    with pytest.raises(ConversationError, match="CARRYON_SECRET"):
        conversation.keep(talk, path.read_bytes(), "turn-1", store)
    assert not store.packs
    assert not store.manifests

    sealed = Sealed(store, SECRET)
    conversation.keep(talk, path.read_bytes(), "turn-1", sealed)
    out = homes / "out"
    restore(out, sealed, sealed.snapshots()[0].id)
    assert sorted(p.name for p in out.iterdir() if p.name != ".carryon") == [
        "about.json",
        "transcript.jsonl",
    ]
    everything = b"".join(store.packs.values()) + b"".join(store.manifests.values())
    assert b"hunter2" not in everything
    assert b"transcript" not in everything


def test_it_is_put_where_the_agent_looks(homes: Path) -> None:
    store = Sealed(MemoryRemote("w~conversation"), SECRET)
    assert conversation.latest(store) is None
    path = claude_transcript(homes)
    talk, _ = conversation.current(payload(path), homes / "work" / "project")
    conversation.keep(talk, path.read_bytes(), "turn-1", store)
    longer = path.read_bytes() + b'{"type":"assistant"}\n'
    conversation.keep(talk, longer, "turn-2", store)
    found = conversation.latest(store)
    assert found
    assert found[0].turn == "turn-2"
    assert found[1] == longer

    there = homes / "new machine" / "project.v2"
    there.mkdir(parents=True)
    back = conversation.put_back(found[0], found[1], there)
    name = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(there.resolve()))
    placed = homes / "claude" / "projects" / name / f"{SESSION}.jsonl"
    assert back.transcript == str(placed)
    assert placed.read_bytes() == longer
    assert placed.stat().st_mode & 0o777 == 0o600
    assert back.command == ["claude", "--resume", SESSION]

    placed.write_bytes(longer + b"{}\n")  # the session went on here
    assert conversation.put_back(found[0], found[1], there).kept_local
    placed.write_bytes(b'{"another":"story"}\n')
    with pytest.raises(ConversationError):
        conversation.put_back(found[0], found[1], there)
    placed.write_bytes(longer[: len(longer) // 2])  # an older state of the same one
    conversation.put_back(found[0], found[1], there)
    assert placed.read_bytes() == longer


def test_a_folder_with_a_long_name(homes: Path) -> None:
    talk = Talk("claude", SESSION, f"-x/{SESSION}.jsonl", "/x")
    back = conversation.put_back(talk, b"{}\n", homes / ("a" * 120) / ("b" * 120))
    assert back.command == ["claude", "--resume", back.transcript]
    assert len(Path(back.transcript).parent.name) <= 210


def test_codex_keeps_its_day_folders(homes: Path) -> None:
    path = codex_transcript(homes)
    talk, _ = conversation.current(payload(path), homes)
    path.rename(homes / "moved away")
    back = conversation.put_back(talk, b"{}\n", homes)
    assert Path(back.transcript) == path
    assert path.read_bytes() == b"{}\n"
    assert back.command == ["codex", "resume", "-C", str(homes.resolve()), SESSION]


def test_a_saved_name_cannot_point_anywhere_else(homes: Path) -> None:
    for agent, session, name in [
        ("claude", SESSION, "../.credentials.json"),
        ("claude", SESSION, f"-x/../{SESSION}.jsonl"),
        ("codex", SESSION, "auth.json"),
        ("codex", "auth", "rollout-1-auth.jsonl"),
        ("claude", "a/../../b", "-x/a/../../b.jsonl"),
    ]:
        talk = Talk(agent, session, name, "/x")  # type: ignore[arg-type]
        with pytest.raises(ConversationError):
            conversation.put_back(talk, b"{}\n", homes)


def test_the_hook_waits_for_what_the_agent_said_last(homes: Path) -> None:
    path = claude_transcript(homes, text="Done: all four\nand more")
    assert conversation.settled(path, "Done: all four", 0) == path.read_bytes()
    path.write_bytes(path.read_bytes() + b'{"half":')
    assert conversation.settled(path, "not there yet", 0.2).endswith(b"}\n")


def test_resume_on_another_machine_and_without_a_secret(
    tmp_path: Path,
    key: str,  # noqa: F811
    url: str,
) -> None:
    def run(home: Path, cwd: Path, *arguments: str, said: str = "", **more: str) -> Any:
        env = environment(key, url) | {
            "HOME": str(home),
            "XDG_STATE_HOME": str(home / "state"),
            "CODEX_HOME": str(home / ".codex"),
        }
        return subprocess.run(
            [str(BIN / "carryon"), *arguments],
            cwd=cwd,
            env=env | more,
            input=said,
            capture_output=True,
            text=True,
            check=False,
        )

    secret = SECRET.hex()
    name = f"project-{uuid.uuid4().hex}"
    old_home, new_home = tmp_path / "old", tmp_path / "new"
    work = tmp_path / "old" / name
    made(work / "a.py", "first\n")
    made(old_home / ".claude" / ".credentials.json", json.dumps({"token": LOGIN}))
    said_so_far = json.dumps({"text": "Wrote a.py"}) + "\n"
    transcript = old_home / ".claude" / "projects" / "-old" / f"{SESSION}.jsonl"
    made(transcript, said_so_far)
    hook = json.dumps(
        {
            "session_id": SESSION,
            "transcript_path": str(transcript),
            "cwd": str(work),
            "last_assistant_message": "Wrote a.py",
        }
    )

    done = run(old_home, work, "hook", "--conversation", said=hook)
    assert done.returncode == 1
    assert "CARRYON_SECRET" in done.stderr
    assert "saved as @1" in done.stderr  # the files are saved all the same
    secretly = {"CARRYON_SECRET": secret, "CARRYON_WORKSPACE": name + "-sealed"}
    done = run(old_home, work, "hook", "--conversation", said=hook, **secretly)
    assert done.returncode == 0, done.stderr

    there = new_home / "elsewhere"
    there.mkdir(parents=True)
    back = run(new_home, there, "resume", str(there), **secretly)
    assert back.returncode == 0, back.stderr
    assert (there / "a.py").read_text() == "first\n"
    command = shlex.split(back.stdout.strip().split("&&")[1])
    assert command == ["claude", "--resume", SESSION]
    [placed] = (new_home / ".claude" / "projects").glob(f"*/{SESSION}.jsonl")
    assert placed.read_text() == said_so_far
    assert not (new_home / ".claude" / ".credentials.json").exists()

    plain = tmp_path / "plain"
    plain.mkdir()
    back = run(new_home, plain, "resume", str(plain), "--workspace", name)
    assert back.returncode == 0
    assert back.stdout == ""
    assert "no conversation" in back.stderr
    assert (plain / "a.py").read_text() == "first\n"
