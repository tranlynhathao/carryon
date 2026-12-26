"""A real agent loses its machine half-way through a job, and another machine goes on.

One run for each agent, `claude` or `codex`, which must be installed and signed in; it spends a
few short prompts of that account. The service is the one at CARRYON_SERVER with CARRYON_KEY.

    python bench/handover.py claude
    python bench/handover.py codex

The agent is told a job of four steps once and does two of them; the folder and the transcript are
then moved away. Three successors do the other two steps:

  resumed   the files and the conversation, from `carryon resume`
  files     the files alone, and the same words as the resumed agent gets
  retold    the files alone, and the job told again

The second "machine" is another folder of this one, and the agents' own folders are shared, so two
things keep it honest. The names and numbers in the job are drawn anew for each run, and Codex runs
with a sandbox that reads only the system and its own project: without it, a successor that was told
nothing went and found the transcript in ~/.codex. The successors without the conversation go first,
while the transcript is out of reach.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import string
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

RESULTS = Path(__file__).parent / "results"
MARKER = ".ai-memory.toml"  # keeps a memory tool of the machine from telling one run of another
MODELS = {"claude": "haiku", "codex": ""}

BRIEF = """\
We are writing a small unit converter in Python, in four steps. I say this only once: keep it in
mind and do not write it down in any file.
Step 1: errors.py with an exception BadUnit, and length.py with {p}_length(value, from_unit,
to_unit) for the units "m", "km" and "mi".
Step 2: mass.py with {p}_mass(value, from_unit, to_unit) for "g", "kg" and "lb".
Step 3: temperature.py with {p}_temperature(value, from_unit, to_unit) for "C", "F" and "K".
Step 4: cli.py, so that `python3 cli.py length 1 km m` prints 1000.0000, and the same for mass
and temperature.
Rules for every step: results are rounded to 4 decimals; an unknown unit raises errors.BadUnit;
every module with units ends with a dict named UNITS whose keys are its units; cli.py prints
exactly 4 decimals and, for a unit it does not know, prints `bad unit` and exits with status {s}."""
NEXT = "Do the next step, only that one. Do not ask me anything."

PROFILE = (
    'permissions={handover={filesystem={":minimal"="read","/opt/homebrew"="read",'
    '":workspace_roots"={"."="write"}}}}'
)
CARRYON = str(Path(sys.executable).parent / "carryon")


class Job:
    """The job of one run: what the agent is told, and how to tell whether it was done."""

    def __init__(self) -> None:
        self.prefix = "".join(random.choices(string.ascii_lowercase, k=3))
        self.status = random.randrange(40, 100)
        self.brief = BRIEF.format(p=self.prefix, s=self.status)
        self.first = self.brief + "\nDo step 1 only now."
        self.retold = self.brief + "\nSome of the steps are done, see the files. " + NEXT

    # What the two last steps have to do, run in the folder by a fresh Python.
    def codes(self) -> dict[str, str]:
        convert = f"t.{self.prefix}_temperature"
        return {
            "temperature converts": "import temperature as t; "
            f"assert {convert}(100, 'C', 'F') == 212.0",
            "temperature raises BadUnit": "import errors, temperature as t\n"
            f"try:\n    {convert}(1, 'C', 'X')\n"
            "except errors.BadUnit:\n    pass\nelse:\n    raise SystemExit(1)",
            "temperature has UNITS": "import temperature as t; "
            "assert set(t.UNITS) == {'C', 'F', 'K'}",
        }

    def commands(self) -> dict[str, tuple[list[str], str, int]]:
        return {
            "cli converts length": (["length", "1", "km", "m"], "1000.0000", 0),
            "cli converts temperature": (["temperature", "100", "C", "F"], "212.0000", 0),
            "cli refuses a bad unit": (["mass", "1", "kg", "x"], "bad unit", self.status),
        }


def checked(folder: Path, job: Job) -> dict[str, bool]:
    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", *arguments],
            cwd=folder,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    found = {name: run("-c", code).returncode == 0 for name, code in job.codes().items()}
    for name, (arguments, printed, status) in job.commands().items():
        done = run("cli.py", *arguments)
        found[name] = (done.stdout.strip(), done.returncode) == (printed, status)
    return found


class Machine:
    """A folder to work in, and what carryon on it is told."""

    def __init__(self, root: Path, name: str, shared: dict[str, str]) -> None:
        self.folder = root / name / "converter"
        self.folder.mkdir(parents=True)
        (self.folder / MARKER).write_text(
            f'project = "carryon-handover-{uuid.uuid4().hex[:8]}"\n[capture]\nnothing = true\n'
        )
        self.env = shared | {"XDG_STATE_HOME": str(root / name / "state")}

    def carryon(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            [CARRYON, *arguments],
            cwd=self.folder.parent,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode:
            sys.exit(f"carryon {arguments[0]} failed: {done.stderr}")
        return done

    def hook(self, agent: str, *options: str) -> None:
        command = " ".join([CARRYON, "hook", "--ignore", MARKER, *options])
        hooks = {"Stop": [{"hooks": [{"type": "command", "command": command, "timeout": 120}]}]}
        name = ".claude/settings.json" if agent == "claude" else ".codex/hooks.json"
        path = self.folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"hooks": hooks}, indent=2) + "\n")


def ask(agent: str, machine: Machine, prompt: str, session: str = "") -> dict[str, Any]:
    """One prompt to the agent, in a new session or in `session`."""
    if agent == "claude":
        command = ["claude", "-p", prompt, "--model", MODELS[agent], "--output-format", "json"]
        command += ["--setting-sources", "project", "--strict-mcp-config"]
        command += ["--permission-mode", "acceptEdits"]
        command += ["--resume", session] if session else []
    else:
        trust = f'projects={{"{machine.folder}"={{trust_level="trusted"}}}}'
        # -C, as in the command `carryon resume` prints: else a session goes on in its old folder.
        command = ["codex", "exec", "-C", str(machine.folder)]
        command += ["resume", session] if session else []
        command += ["--json", "--skip-git-repo-check", "--ignore-user-config"]
        command += ["--dangerously-bypass-hook-trust", "-c", trust]
        command += ["-c", PROFILE, "-c", 'default_permissions="handover"']
        command += ["-c", 'approval_policy="never"']
        command += ["-c", 'model_reasoning_effort="low"', prompt]
    start = time.perf_counter()
    done = subprocess.run(
        command,
        cwd=machine.folder,
        env=machine.env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    seconds = round(time.perf_counter() - start, 1)
    if done.returncode:
        sys.exit(f"{agent} failed: {done.stderr[-2000:]}\n{done.stdout[-2000:]}")
    said = summary_claude(done.stdout) if agent == "claude" else summary_codex(done.stdout)
    return said | {"seconds": seconds}


def summary_claude(out: str) -> dict[str, Any]:
    said = json.loads(out)
    used = said["usage"]
    cached = used.get("cache_read_input_tokens", 0)
    fresh = used["input_tokens"] + used.get("cache_creation_input_tokens", 0)
    return {
        "session": said["session_id"],
        "steps": said["num_turns"],
        "input_tokens": fresh + cached,
        "cached_tokens": cached,
        "output_tokens": used["output_tokens"],
        "answer": said.get("result", "")[:600],
    }


def summary_codex(out: str) -> dict[str, Any]:
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    used = [e["usage"] for e in events if e["type"] == "turn.completed"][-1]
    thread = [e["thread_id"] for e in events if e["type"] == "thread.started"]
    said = [i["text"] for i in items if i["type"] == "agent_message"]
    return {
        "session": thread[-1],
        "steps": sum(i["type"] != "error" for i in items),
        "input_tokens": used["input_tokens"],
        "cached_tokens": used["cached_input_tokens"],
        "output_tokens": used["output_tokens"],
        "answer": (said[-1] if said else "")[:600],
    }


def per_call(record: dict[str, Any]) -> None:
    """Codex counts tokens for the whole session so far: give each call what it added."""
    sofar: dict[str, dict[str, int]] = {}
    after = [
        call for arm in ("files", "retold", "resumed") for call in record["after"][arm]["calls"]
    ]
    for call in [*record["before"], *after]:
        total = {name: call[name] for name in ("input_tokens", "cached_tokens", "output_tokens")}
        for name, count in total.items():
            call[name] = count - sofar.get(call["session"], {}).get(name, 0)
        sofar[call["session"]] = total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("agent", choices=sorted(MODELS))
    parser.add_argument("--root", type=Path, help="an empty folder to work in")
    args = parser.parse_args()
    agent = args.agent
    root = (args.root or Path(tempfile.mkdtemp(prefix="handover-"))).resolve()
    keep = ("HOME", "USER", "PATH", "LANG", "CARRYON_SERVER", "CARRYON_KEY")
    shared = {name: os.environ[name] for name in keep if name in os.environ}
    shared |= {"TERM": "dumb", "CARRYON_SECRET": os.urandom(32).hex()}
    here = str(Path(sys.executable).parent)  # the agent's python3 is the system's
    shared["PATH"] = os.pathsep.join(p for p in shared["PATH"].split(os.pathsep) if p != here)
    job = Job()
    workspace = f"handover-{agent}-{uuid.uuid4().hex[:8]}"
    shared["CARRYON_WORKSPACE"] = workspace
    version = subprocess.run([agent, "--version"], capture_output=True, text=True, check=False)
    record: dict[str, Any] = {
        "agent": version.stdout.strip().splitlines()[-1],
        "model": MODELS[agent] or "the account's default, reasoning effort low",
        "date": time.strftime("%Y-%m-%d"),
        "brief": job.brief,
    }

    old = Machine(root, "machine-a", shared)
    old.hook(agent, "--conversation")
    first = ask(agent, old, job.first)
    second = ask(agent, old, NEXT, first["session"])
    record["before"] = [first, second]
    if not (old.folder / "mass.py").exists():
        sys.exit(f"step 2 was not done: {second['answer']}")
    at_loss = old.carryon("log").stdout.strip().splitlines()[-1].split()[1]

    # The machine is lost: its folder and the transcript of the session.
    lost = root / "lost"
    lost.mkdir()

    home = Path.home()
    pattern = (
        f".claude/projects/*/{first['session']}.jsonl"
        if agent == "claude"
        else f".codex/sessions/*/*/*/rollout-*-{first['session']}.jsonl"
    )
    [transcript] = home.glob(pattern)
    record["transcript_bytes"] = transcript.stat().st_size
    shutil.move(transcript, lost / transcript.name)
    shutil.move(old.folder, lost / "converter")
    lost.chmod(0)  # out of reach of the successors until the run is over

    arms: dict[str, Any] = {}
    for arm, prompt in (("files", NEXT), ("retold", job.retold), ("resumed", NEXT)):
        machine = Machine(root, f"machine-{arm}", shared)
        session = ""
        if arm == "resumed":
            back = machine.carryon("resume", str(machine.folder), "--ignore", MARKER)
            record["resume"] = {"stderr": back.stderr, "command": back.stdout.strip()}
            session = first["session"]
        else:  # files alone, saved from here on in a workspace of its own
            machine.carryon("restore", at_loss, str(machine.folder), "--ignore", MARKER)
            machine.env["CARRYON_WORKSPACE"] = f"{workspace}-{arm}"
            del machine.env["CARRYON_SECRET"]  # nothing of the lost session can be opened
            machine.hook(agent)
        calls = []
        for number in (3, 4):
            said = ask(agent, machine, prompt, session)
            session = said["session"]
            calls.append(said)
            print(f"{agent} {arm} step {number}: {said['steps']} steps, {said['seconds']} s")
        arms[arm] = {"calls": calls, "checks": checked(machine.folder, job)}
        print(f"{agent} {arm}: {sum(arms[arm]['checks'].values())} of 6 checks")
    record["after"] = arms
    lost.chmod(0o700)
    if agent == "codex":
        per_call(record)
    RESULTS.mkdir(exist_ok=True)
    out = json.dumps(record, indent=1).replace(str(root), "WORK").replace(str(home), "~")
    out = out.replace(re.sub(r"[^A-Za-z0-9]", "-", str(root)), "WORK")  # as Claude names folders
    (RESULTS / f"handover-{agent}.json").write_text(out + "\n")


if __name__ == "__main__":
    main()
