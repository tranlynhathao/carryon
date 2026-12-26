"""The job done by the agent without any loss, straight on this machine: says whether the model
can do it at all, and how long a turn takes.

    python3 deploy/test/probe.py --runs 3
"""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from job import Job

HERE = Path(__file__).parent


def codex(home: Path, folder: Path, message: str, session: str) -> tuple[str, dict]:
    command = ["codex", "exec", "--json", "--skip-git-repo-check"]
    command += ["resume", session, message] if session else [message]
    start = time.monotonic()
    done = subprocess.run(
        command,
        cwd=folder,
        env=os.environ | {"CODEX_HOME": str(home)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    events = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    used = [e["usage"] for e in events if e["type"] == "turn.completed"]
    thread = [e["thread_id"] for e in events if e["type"] == "thread.started"]
    said = [i["text"] for i in items if i["type"] == "agent_message"]
    record = {
        "seconds": round(time.monotonic() - start, 1),
        "status": done.returncode,
        "usage": used[-1] if used else None,
        "commands": [i["command"] for i in items if i["type"] == "command_execution"],
        "said": said[-1][:200] if said else "",
    }
    if done.returncode or not used:
        record["stderr"] = done.stderr[-3000:]
        record["errors"] = [i for i in items if i["type"] == "error"][:5]
    return (thread[0] if thread else session), record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    passed = 0
    for seed in range(args.runs):
        job = Job(seed)
        with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as scratch:
            home, folder = Path(scratch) / "home", Path(scratch) / "work"
            home.mkdir()
            folder.mkdir()
            shutil.copy("/etc/codex-test/config.toml", home)
            session = ""
            for turn, message in enumerate(job.messages, 1):
                session, record = codex(home, folder, message, session)
                print(json.dumps({"seed": seed, "turn": turn} | record), flush=True)
            checks = job.check(folder)
            passed += all(checks.values())
            print(json.dumps({"seed": seed, "checks": checks}), flush=True)
    print(f"{passed} of {args.runs} jobs done")


if __name__ == "__main__":
    main()
