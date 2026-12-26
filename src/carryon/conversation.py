"""Carrying an agent's conversation along: the transcript of one session, saved with the turn it
belongs to, and put back where that agent looks for it.

A transcript holds whatever the agent read and wrote, secrets among it, so it is only saved sealed.
It is kept in a workspace of its own, so that the folder's snapshots stay what the folder holds.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Literal

import msgspec

from .remote import Remote
from .restore import restore
from .save import save
from .sealed import Sealed
from .wire import CONVERSATIONS

Agent = Literal["claude", "codex"]

SESSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{7,127}")
# Where below an agent's folder of sessions a transcript may lie, and what it may be called.
PLACES = {
    "claude": r"[^/]+/{session}\.jsonl",
    "codex": r"(?:\d{{4}}/\d\d/\d\d/)?rollout-[0-9T:-]+-{session}\.jsonl",
}
LONGEST_NAME = 200  # Claude Code shortens a longer folder name in a way of its own
ABOUT, TRANSCRIPT = "about.json", "transcript.jsonl"


class ConversationError(RuntimeError):
    """A conversation that cannot be saved or put back."""


class Talk(msgspec.Struct):
    agent: Agent
    session: str
    path: str
    """Of the transcript, below the agent's folder of sessions."""
    folder: str
    """Where the agent worked."""
    turn: str = ""
    """The snapshot of that folder it was saved with."""


class Resumed(msgspec.Struct):
    agent: Agent
    session: str
    transcript: str
    command: list[str]
    kept_local: bool = False
    """What was there already goes further than what was saved."""


def workspace_for(workspace: str) -> str:
    """Where the conversations of a workspace are kept."""
    return workspace + CONVERSATIONS


def sessions(agent: Agent) -> Path:
    """The folder an agent keeps its transcripts in."""
    if agent == "claude":
        home = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
        return Path(home) / "projects"
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def _fits(agent: Agent, session: str, path: str) -> bool:
    if not SESSION.fullmatch(session) or ".." in path.split("/"):
        return False
    return bool(re.fullmatch(PLACES[agent].format(session=re.escape(session)), path))


def current(payload: str, folder: Path) -> tuple[Talk, Path]:
    """The conversation a Stop hook speaks of, and its transcript.

    Only a plain file named after the session, where the agent keeps its transcripts, is taken:
    whatever else a payload names, such as a file of credentials, is refused.
    """
    said = json.loads(payload or "{}")
    session, given = said.get("session_id"), said.get("transcript_path")
    if not isinstance(session, str) or not isinstance(given, str) or not given:
        raise ConversationError("the hook names no transcript")
    named = Path(given)
    agents: tuple[Agent, ...] = ("claude", "codex")
    for agent in agents:
        try:
            below = named.resolve(strict=True).relative_to(sessions(agent).resolve()).as_posix()
        except (OSError, ValueError):
            continue
        info = named.lstat()
        if _fits(agent, session, below) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            return Talk(agent, session, below, str(folder.resolve())), named
    raise ConversationError(f"{given} is not the transcript of session {session}")


def _read(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        return f.read()


def settled(path: Path, message: str, patience: float = 3.0) -> bytes:
    """The transcript's whole lines, once it holds `message`, the agent's last.

    Claude Code writes its transcript behind the conversation, so a Stop hook can be there first.
    """
    first = message.strip().split("\n")[0][:80]
    needle = msgspec.json.encode(first)[1:-1]
    deadline = time.monotonic() + patience
    while True:
        data = _read(path)
        if needle in data[-(1 << 20) :] or time.monotonic() > deadline:
            return data[: data.rfind(b"\n") + 1]
        time.sleep(0.1)


def keep(talk: Talk, data: bytes, turn: str, remote: Remote) -> str:
    """Save a transcript as it goes with the snapshot `turn` of its folder."""
    if not isinstance(remote, Sealed):
        raise ConversationError("a conversation is only saved sealed: set CARRYON_SECRET")
    with tempfile.TemporaryDirectory(prefix="carryon-") as scratch:
        staging = Path(scratch)
        (staging / TRANSCRIPT).write_bytes(data)
        (staging / ABOUT).write_bytes(msgspec.json.encode(msgspec.structs.replace(talk, turn=turn)))
        return save(staging, remote, note="conversation").snapshot


def latest(remote: Remote) -> tuple[Talk, bytes] | None:
    """The newest conversation saved, and its transcript."""
    listed = remote.snapshots()
    if not listed:
        return None
    with tempfile.TemporaryDirectory(prefix="carryon-") as scratch:
        staging = Path(scratch) / "conversation"
        restore(staging, remote, listed[0].id)
        try:
            talk = msgspec.json.decode(_read(staging / ABOUT), type=Talk)
            data = _read(staging / TRANSCRIPT)
        except (OSError, msgspec.DecodeError) as e:
            raise ConversationError(f"the saved conversation cannot be read: {e}") from e
    return talk, data


def _project_name(folder: Path) -> str:
    """What Claude Code calls the sessions of a folder: every other character than an ASCII letter
    or digit becomes "-", one for each UTF-16 unit."""
    given = os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME", "")
    if os.environ.get("CLAUDE_CONFIG_DIR") and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", given):
        return given
    return "".join(
        c if c.isascii() and c.isalnum() else "-" * (len(c.encode("utf-16-le", "replace")) // 2)
        for c in str(folder)
    )


def put_back(talk: Talk, data: bytes, folder: Path) -> Resumed:
    """Write a transcript where its agent looks for it when it works in `folder`."""
    folder = folder.resolve()
    if not _fits(talk.agent, talk.session, talk.path):
        raise ConversationError("the saved conversation names an impossible file")
    if talk.agent == "claude":
        name = _project_name(folder)
        long = len(name) > LONGEST_NAME
        if long:  # Claude Code would not look here: the path is given to it instead
            name = f"{name[:LONGEST_NAME]}-carryon"
        path = sessions("claude") / name / f"{talk.session}.jsonl"
        command = ["claude", "--resume", str(path) if long else talk.session]
    else:
        path = sessions("codex") / talk.path
        command = ["codex", "resume", "-C", str(folder), talk.session]
    resumed = Resumed(talk.agent, talk.session, str(path), command)
    if path.is_symlink():
        raise ConversationError(f"{path} is a link")
    if path.exists():
        there = _read(path)
        if there.startswith(data):
            resumed.kept_local = True
            return resumed
        if not data.startswith(there):
            raise ConversationError(f"{path} holds another conversation than the one saved")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, written = tempfile.mkstemp(dir=path.parent, prefix=".carryon-")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(written, path)
    return resumed
