"""A real coding agent with an open model loses its machine in the middle of a turn: how often it
still finishes its job, how much it does again, and how long until it goes on.

The agent is Codex CLI in the pod of deploy/agent-pod.yaml; the model is served by llama.cpp on the
machine the kind cluster runs on. The job of job.py has four turns, and the pod or its node is
killed while the third is running. Ways of going on:

  carryon      the pod as shipped: files and conversation come back, the next message goes to
               the same session
  files        carryon without the conversation: the files come back, a new session gets the same
               message
  told-again   as files, but the message also repeats the whole plan
  nothing      no carryon: the pod starts empty, and the job is given again from the start

A turn that has not ended after TURN_LIMIT seconds is stopped and noted, and the job goes on: it
is judged, like any other, by what its files do at the end.

Run against the kind cluster of kind.yaml, with the chart installed as `carryon`, the Secret
`agent`, and the images `carryon:test` and `codex-agent:test`.

    python3 deploy/test/agent_chaos.py --way carryon --how node --runs 5 --out out.json
"""

import argparse
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

from job import Job

HERE = Path(__file__).parent
WAYS = ("carryon", "files", "told-again", "nothing")
LIMIT = 900  # seconds to wait for anything
TURN_LIMIT = 240  # a turn takes some 15 s; a small model now and then never ends one
TURN = 2  # counted from 0: the one that is cut off


def run(*command: str, check: bool = True, text: str = "") -> str:
    done = subprocess.run(command, capture_output=True, text=True, input=text, check=False)
    if check and done.returncode:
        sys.exit(f"{' '.join(command)}: {done.stderr}")
    return done.stdout


def kubectl(*arguments: str, check: bool = True, text: str = "") -> str:
    return run("kubectl", *arguments, check=check, text=text)


def until(what: str, look):  # type: ignore[no-untyped-def]
    end = time.monotonic() + LIMIT
    while time.monotonic() < end:
        if (found := look()) is not None:
            return found
        time.sleep(0.5)
    print(kubectl("get", "pods,nodes", "-o", "wide"))
    print(kubectl("describe", "pods", "-l", "app=agent"))
    sys.exit(f"gave up waiting for {what}")


def manifest(way: str, workspace: str) -> str:
    """deploy/agent-pod.yaml with Codex as its agent, changed as the way asks."""
    text = (HERE.parent / "agent-pod.yaml").read_text()
    text = re.sub(r"ghcr\.io/tranlynhathao/carryon:\S+", "carryon:test", text)
    text = text.replace("value: project }", f"value: {workspace} }}")
    agent = (
        "image: codex-agent:test\n"
        "          command: [sh, -c, 'mkdir -p $CODEX_HOME && cp /etc/codex-test/*.toml"
        " /etc/codex-test/hooks.json $CODEX_HOME/ && touch /tmp/ready && exec sleep infinity']\n"
        "          readinessProbe: { exec: { command: [test, -f, /tmp/ready] }, periodSeconds: 1 }"
    )
    if text.count("image: your-agent-image") != 1 or text.count(", --conversation]") != 1:
        sys.exit("agent-pod.yaml is not what this test expects")
    text = text.replace("image: your-agent-image", agent)
    if way in ("files", "told-again"):
        text = text.replace(", --conversation]", "]")
    if way == "nothing":  # the agent's container alone, with the folders spelled out
        head, rest = text.split("      initContainers:\n")
        mounts = ", ".join(
            f"{{ name: {n}, mountPath: {p} }}"
            for n, p in (("work", "/work"), ("home", "/home/agent"), ("run", "/run/carryon"))
        )
        agents = rest.split("      containers:\n")[1].replace("*volumes", f"[{mounts}]")
        # As without carryon anywhere: the folder to work in is made by the agent's own user, or
        # it would belong to root and nothing could be written there.
        prepare = (
            "      initContainers:\n"
            "        - name: prepare\n"
            "          image: codex-agent:test\n"
            "          command: [mkdir, -p, /work/project]\n"
            "          volumeMounts: [{ name: work, mountPath: /work }]\n"
        )
        text = head + prepare + "      containers:\n" + agents
    return text


def agent_pod(old: str = "") -> tuple[str, str] | None:
    """A ready pod of the agent other than `old` that is not on its way out, and its node."""
    pods = json.loads(kubectl("get", "pods", "-l", "app=agent", "-o", "json"))["items"]
    for pod in pods:
        statuses = pod.get("status", {}).get("containerStatuses", [])
        if (
            pod["metadata"]["name"] != old
            and "deletionTimestamp" not in pod["metadata"]
            and statuses
            and all(s["ready"] for s in statuses)
        ):
            return pod["metadata"]["name"], pod["spec"]["nodeName"]
    return None


def codex(pod: str, message: str, session: str) -> subprocess.Popen[str]:
    command = ["kubectl", "exec", pod, "-c", "agent", "--", "timeout", str(TURN_LIMIT)]
    command += ["codex", "exec", "--json"]
    command += ["--skip-git-repo-check", "--dangerously-bypass-hook-trust"]
    command += ["resume", session, message] if session else [message]
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finished(process: subprocess.Popen[str]) -> dict[str, object]:
    """What a turn that ran to its end, or was stopped at the limit, said of itself."""
    out, err = process.communicate(timeout=LIMIT)
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    used = [e["usage"] for e in events if e["type"] == "turn.completed"]
    stopped = process.returncode == 124
    if not stopped and (process.returncode or not used):
        errors = [i for i in items if i["type"] == "error"]
        sys.exit(f"the agent failed: {err[-3000:]} {errors[-3:]} {out[-1000:]}")
    said = [i["text"] for i in items if i["type"] == "agent_message"]
    return {
        "session": next(e["thread_id"] for e in events if e["type"] == "thread.started"),
        "commands": [i["command"] for i in items if i["type"] == "command_execution"][:4],
        "commands_run": sum(i["type"] == "command_execution" for i in items),
        "stopped_at_the_limit": stopped,
        "said": said[-1] if said else "",
        "usage": used[-1] if used else None,
    }


def saves(pod: str) -> int:
    return kubectl("logs", pod, "-c", "sidecar", check=False).count("saved a turn")


def one_run(way: str, how: str, number: int, seed: int) -> dict[str, object]:
    job = Job(seed)
    draw = random.Random(seed)
    workspace = f"{way}-{how}-{number}-{seed}"
    kubectl("delete", "deploy", "agent", "--ignore-not-found", "--wait=true")
    listed = ["get", "pods", "-l", "app=agent", "-o", "name"]
    until("the last pod to go", lambda: None if kubectl(*listed) else True)
    kubectl("apply", "-f", "-", text=manifest(way, workspace))
    pod, node = until("the first pod", agent_pod)

    turns: list[dict[str, object]] = []
    session = ""

    def ask(number_: int, message: str, lost: bool) -> None:
        nonlocal session
        start = time.monotonic()
        said = finished(codex(pod, message, session))
        session = str(said.pop("session"))
        record = {"message": number_ + 1, "after_loss": lost, "pod": pod} | said
        turns.append(record | {"seconds": round(time.monotonic() - start, 1)})
        if way != "nothing" and not said["stopped_at_the_limit"]:  # safe once the sidecar says so
            due = sum(1 for t in turns if t["pod"] == pod and not t["stopped_at_the_limit"])
            until("the save", lambda: True if saves(pod) >= due else None)

    for k in range(TURN):
        ask(k, job.messages[k], False)

    # The third turn, cut off somewhere between a fifth and nine tenths of the time the second took.
    doomed = codex(pod, job.messages[TURN], session)
    time.sleep(draw.uniform(0.2, 0.9) * min(float(turns[-1]["seconds"]), 30))  # type: ignore
    mid_turn = doomed.poll() is None
    start = time.monotonic()
    if how == "pod":
        kubectl("delete", "pod", pod, "--grace-period=0", "--force", "--wait=false")
    else:
        run("docker", "kill", node)
    old, old_node = pod, node
    pod, node = until("a successor", lambda: agent_pod(old))
    ready = round(time.monotonic() - start, 1)
    taken = kubectl("logs", pod, "-c", "take", check=False) if way != "nothing" else ""
    doomed.kill()
    doomed.communicate()

    if way == "nothing":
        session, rest = "", list(enumerate(job.messages))
    else:
        rest = list(enumerate(job.messages))[TURN:]
        if way == "files":
            session = ""
        if way == "told-again":
            session = ""
            rest[0] = (TURN, job.retold)
    again = 0.0
    for k, message in rest:
        ask(k, message, True)
        if k == TURN:  # back where it was
            again = round(time.monotonic() - start, 1)

    script = (HERE / "job.py").read_text()
    found = kubectl(
        "exec", "-i", pod, "-c", "agent", "--", "python3", "-", "check", str(seed), text=script
    )
    checks = json.loads(found.splitlines()[-1])
    if how == "node":
        run("docker", "start", old_node)
        kubectl("wait", "--for=condition=Ready", f"node/{old_node}", f"--timeout={LIMIT}s")
    return {
        "way": way,
        "how": how,
        "seed": seed,
        "killed_mid_turn": mid_turn,
        "nodes": [old_node, node],
        "restore_said": taken.splitlines(),
        "messages": job.messages if way != "told-again" else [job.retold],
        "seconds_to_ready": ready,
        "seconds_until_back": again,
        "turns_done_again": sum(
            1 for t in turns if t["after_loss"] and int(str(t["message"])) <= TURN
        ),
        "done": all(checks.values()),
        "turns_stopped": sum(bool(t["stopped_at_the_limit"]) for t in turns),
        "checks": checks,
        "turns": turns,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--way", choices=WAYS, action="append", help="default: all four")
    parser.add_argument("--how", choices=("pod", "node"), required=True)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--seed", type=int, default=1, help="of the first run")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    records = []
    # The ways take turns on one cluster, a job each with the same numbers, so that their times
    # are those of the same machine and model server.
    for number in range(args.runs):
        for way in args.way or WAYS:
            record = one_run(way, args.how, number, args.seed + number)
            records.append(record)
            print(json.dumps({k: v for k, v in record.items() if k != "turns"}), flush=True)
            args.out.write_text(json.dumps(records, indent=1) + "\n")


if __name__ == "__main__":
    main()
