"""Stands in for a coding agent in the test on Kubernetes: a job of many turns, each a file
written piece by piece, a line in its transcript and the word to the sidecar that it ended."""

import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path

STEPS, SECONDS = 40, 6.0
WORK = Path("/work/project")

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # as process 1 it would ignore it
sessions = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-project"
sessions.mkdir(parents=True, exist_ok=True)
found = sorted(sessions.glob("*.jsonl"))
session = found[0].stem if found else str(uuid.uuid4())
transcript = sessions / f"{session}.jsonl"
remembered = len(transcript.read_text().splitlines()) if transcript.exists() else 0

steps = WORK / "steps"
steps.mkdir(parents=True, exist_ok=True)
done = len(list(steps.glob("*.txt")))
half = steps / f".{done + 1}.part"  # the turn that was cut off, if the disk kept it
pieces = len(half.read_text().splitlines()) if half.exists() else 0
print(f"RESUMED done={done} remembered={remembered} half={pieces}", flush=True)
for n in range(300):  # something for a restore to do
    data = WORK / "data" / f"{n:03}.txt"
    if not data.exists():
        data.parent.mkdir(exist_ok=True)
        data.write_text(f"{n}\n" * 2000)

for k in range(done + 1, STEPS + 1):
    part = steps / f".{k}.part"
    with part.open("w") as f:
        for i in range(10):
            f.write(f"step {k} piece {i}\n")
            f.flush()
            time.sleep(SECONDS / 10)
    part.rename(steps / f"{k:03}.txt")
    with transcript.open("a") as f:
        f.write(json.dumps({"turn": k, "said": f"did step {k}"}) + "\n")
    payload = {
        "session_id": session,
        "transcript_path": str(transcript),
        "cwd": str(WORK),
        "last_assistant_message": f"did step {k}",
    }
    written = Path("/run/carryon/turn.new")
    written.write_text(json.dumps(payload))
    written.rename("/run/carryon/turn.json")
    print(f"DONE {k}", flush=True)
    time.sleep(1)

print("FINISHED", flush=True)
while True:
    time.sleep(3600)
