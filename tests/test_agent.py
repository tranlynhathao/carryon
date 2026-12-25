import json
import os
import shlex
import subprocess
import sys
import tomllib
import uuid
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.types import TextContent
from starlette.applications import Starlette

EXAMPLES = Path(__file__).parent.parent / "examples"
BIN = Path(sys.executable).parent  # where `carryon` is, as after `uv tool install`


def environment(key: str, url: str) -> dict[str, str]:
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("CARRYON_", "CLAUDE_"))}
    path = f"{BIN}{os.pathsep}{keep['PATH']}"
    return keep | {"CARRYON_KEY": key, "CARRYON_SERVER": url, "PATH": path}


@pytest.fixture
def key(app: Starlette) -> str:
    """The key of a tenant of this test's own."""
    mine = uuid.uuid4().hex
    app.state.catalog.add_tenant(mine)
    return mine


def test_an_mcp_client_looks_back_goes_back_and_forks(tmp_path: Path, key: str, url: str) -> None:
    work = tmp_path / "project"
    work.mkdir()
    (work / "a.py").write_text("first\n")
    configured = json.loads((EXAMPLES / "claude-code-mcp.json").read_text())
    server = configured["mcpServers"]["carryon"]
    env = environment(key, url)
    params = StdioServerParameters(
        command=str(BIN / server["command"]), args=server["args"], env=env, cwd=work
    )

    async def session() -> None:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()

            async def call(tool: str, **arguments: str) -> str:
                result = await client.call_tool(tool, arguments)
                text = "".join(c.text for c in result.content if isinstance(c, TextContent))
                assert not result.is_error, text
                return text

            tools = {t.name for t in (await client.list_tools()).tools}
            assert tools == {"log", "diff", "save", "restore", "fork"}
            assert await call("log") == "nothing is saved yet"
            assert (await call("save", note="one file")).startswith("saved as @1")
            (work / "a.py").write_text("second\n")
            (work / "b.py").write_text("new\n")
            assert await call("diff", old="@1") == "M  a.py\nA  b.py"
            assert "one file" in await call("log")
            said = await call("restore", turn="@1")
            assert "@2" in said, said
            assert (work / "a.py").read_text() == "first\n"
            assert not (work / "b.py").exists()
            await call("fork", turn="@2", workspace="attempt", folder="attempt")
            assert (tmp_path / "attempt" / "b.py").read_text() == "new\n"
            wrong = await client.call_tool("restore", {"turn": "@9"})
            assert wrong.is_error
            (tmp_path / "link").symlink_to(tmp_path / "elsewhere")
            for name in ("..", "../out", str(tmp_path / "out"), "a/b", "project", "link"):
                asked = {"turn": "@2", "workspace": "other", "folder": name}
                assert (await client.call_tool("fork", asked)).is_error, name
            assert not (tmp_path / "out").exists()
            assert not (tmp_path / "elsewhere").exists()

    anyio.run(session)


@pytest.mark.parametrize("settings", ["claude-code-settings.json", "codex-hooks.json"])
def test_the_hook_as_configured_saves_the_turn(
    tmp_path: Path, key: str, url: str, settings: str
) -> None:
    work = tmp_path / "project"
    (work / "sub").mkdir(parents=True)
    (work / "a.py").write_text("made in this turn\n")
    [hook] = json.loads((EXAMPLES / settings).read_text())["hooks"]["Stop"][0]["hooks"]
    said = {
        "session_id": "s",
        "hook_event_name": "Stop",
        "cwd": str(work),
        "stop_hook_active": False,
        "last_assistant_message": "Added a.py\n\nmore text",
    }
    env = environment(key, url)
    if settings.startswith("claude"):
        env["CLAUDE_PROJECT_DIR"] = str(work)
        said["cwd"] = str(work / "sub")

    def fire(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            shlex.split(hook["command"]),
            input=json.dumps(said),
            env=env,
            cwd=work,
            capture_output=True,
            text=True,
            timeout=hook["timeout"],
        )

    done = fire(env)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    log = subprocess.run(
        ["carryon", "log", "--workspace", "project"], env=env, capture_output=True, text=True
    )
    assert "Added a.py" in log.stdout
    assert "1 files" in " ".join(log.stdout.split())
    # A service that cannot be reached must not keep the agent going: 2 would.
    lost = fire(env | {"CARRYON_SERVER": "http://127.0.0.1:1"})
    assert (lost.returncode, lost.stdout) == (1, ""), lost.stderr


def test_the_codex_example_is_valid_toml() -> None:
    server = tomllib.loads((EXAMPLES / "codex-config.toml").read_text())["mcp_servers"]["carryon"]
    assert [server["command"], *server["args"]] == ["carryon", "mcp"]
    assert "CARRYON_KEY" in server["env_vars"]
