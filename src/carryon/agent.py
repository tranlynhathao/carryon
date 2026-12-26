"""What a coding agent uses: an MCP server over one folder, and a hook that saves after a turn."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

from .remote import Remote
from .restore import restore
from .save import save
from .workspace import diff, fork, turn_id

INSTRUCTIONS = (
    "Saved states of the folder you work in, one for each turn. Use `log` to see them, `diff` to"
    " see what a turn changed, `restore` to put the folder back as it was after a turn, and `fork`"
    " to try something else from a turn without touching this folder."
)

Connect = Callable[[str], Remote]
"""The remote of the workspace with a given name."""


def workspace_of(folder: Path) -> str:
    """The workspace a folder is saved in unless it is told: CARRYON_WORKSPACE, or its name."""
    return os.environ.get("CARRYON_WORKSPACE") or folder.resolve().name or "default"


class Folder:
    """One folder and its turns, in words."""

    def __init__(
        self, folder: Path, connect: Connect, name: str, ignore: frozenset[bytes] = frozenset()
    ) -> None:
        self.folder, self.connect, self.ignore = folder.resolve(), connect, ignore
        self.remote = connect(name)

    def save(self, note: str = "") -> str:
        """Save the folder as it is now. `note` says what was done since the last save."""
        return self.saved(note)[1]

    def saved(self, note: str = "") -> tuple[str, str]:
        """Save, and give the snapshot's id along with the words for it."""
        done = save(self.folder, self.remote, ignore=self.ignore, note=note)
        name = self._name(done.snapshot)
        words = f"saved as {name}: {done.files} files, {done.read} of them read"
        return done.snapshot, words

    def log(self) -> str:
        """The saved turns of this folder, the oldest first: number, id, time, size and note."""
        turns = self.remote.snapshots()[::-1]
        if not turns:
            return "nothing is saved yet"
        return "\n".join(
            f"@{n}  {s.id[:12]}  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s.created_at))}"
            f"  {s.files} files, {s.bytes} bytes  {s.note}".rstrip()
            for n, s in enumerate(turns, 1)
        )

    def diff(self, old: str, new: str = "") -> str:
        """Paths that differ between two turns, such as "@2" and "@-1" (the newest): A added,
        R removed, M changed. Without `new`, the folder is saved first and compared with `old`."""
        before = turn_id(self.remote, old)
        after = turn_id(self.remote, new) if new else self._keep(f"to compare with {old}")
        changes = diff(self.remote, before, after)
        letters = {"added": "A", "removed": "R", "changed": "M"}
        return "\n".join(f"{letters[w]}  {os.fsdecode(p)}" for w, p in changes) or "no differences"

    def restore(self, turn: str) -> str:
        """Put the folder back as it was after a turn, such as "@3". What it holds now is saved
        first, so that this can be undone. Files are changed where they are."""
        snapshot = turn_id(self.remote, turn)
        kept = self._keep(f"before going back to {turn}")
        done = restore(
            self.folder,
            self.remote,
            snapshot,
            overwrite=True,
            in_place=True,
            ignore=self.ignore,
        )
        return (
            f"the folder is as after {turn}: {done.written} of its {done.files} files written."
            f" What it held before is {self._name(kept)}."
        )

    def fork(self, turn: str, workspace: str, folder: str = "") -> str:
        """Start a workspace of its own from a turn, leaving this folder as it is. With `folder`,
        a plain name, its files are put in a new or empty folder of that name beside this one."""
        where = self._beside(folder) if folder else None  # refused before anything is made
        into = self.connect(workspace)
        first = fork(self.remote, turn_id(self.remote, turn), into)
        if where is None:
            return f"workspace {workspace} starts at {first[:12]}"
        restore(where, into, first, ignore=self.ignore)
        return f"workspace {workspace} starts at {first[:12]}, with its files in {where}"

    def _beside(self, name: str) -> Path:
        """The folder `name` next to this one. An agent may have been talked into anything, so it
        does not get to say where on the machine files are written."""
        where = self.folder.parent / name
        if name in (".", "..") or Path(name).name != name:
            raise ValueError("the new folder is given by a name alone, without any path")
        if where == self.folder or where.is_symlink():
            raise ValueError(f"{name} is this folder or a link: give another name")
        return where

    def _keep(self, note: str) -> str:
        return save(self.folder, self.remote, ignore=self.ignore, note=note).snapshot

    def _name(self, snapshot: str) -> str:
        ids = [s.id for s in self.remote.snapshots()][::-1]
        return f"@{ids.index(snapshot) + 1}" if snapshot in ids else snapshot[:12]


def serve_mcp(folder: Folder) -> None:
    """Offer the folder's turns to an MCP client on stdin and stdout."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("carryon", instructions=INSTRUCTIONS)
    for tool in (folder.log, folder.diff, folder.save, folder.restore, folder.fork):
        server.tool()(tool)
    server.run("stdio")


def after_turn(payload: str) -> tuple[Path, str]:
    """The folder to save and the note, from what Claude Code or Codex tells a Stop hook."""
    said = json.loads(payload or "{}")
    # Claude Code's cwd moves with the shell; the project folder does not.
    folder = Path(os.environ.get("CLAUDE_PROJECT_DIR") or said.get("cwd") or ".")
    last = (said.get("last_assistant_message") or "").strip()
    return folder, last.splitlines()[0][:200] if last else "turn"
