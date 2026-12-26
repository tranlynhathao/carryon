"""Takes the agent's pod and its node away again and again, in the middle of turns, and counts
what was lost and how long it took to go on. Run against the kind cluster of kind.yaml, with the
chart installed as `carryon`, the Secret `agent` and the image `carryon:test`.

python3 deploy/test/chaos.py --out kubernetes.json
"""

import argparse
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
PLAN = ["delete", "force", "node", "delete", "force", "node", "cut off", "cut off"]
STEPS = 40
LIMIT = 600  # seconds to wait for anything

CHECK = """
import pathlib, sys
root = pathlib.Path(sys.argv[1])
for k in range(1, 41):
    text = (root / "steps" / f"{k:03}.txt").read_text()
    assert text == "".join(f"step {k} piece {i}\\n" for i in range(10)), k
assert len(list((root / "data").iterdir())) == 300
print("all 40 steps and 300 files as written")
"""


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


def agents() -> list[tuple[str, str]]:
    """The agent's pods that are not on their way out, with their nodes."""
    pods = json.loads(kubectl("get", "pods", "-l", "app=agent", "-o", "json"))["items"]
    return [
        (p["metadata"]["name"], p["spec"].get("nodeName", ""))
        for p in pods
        if "deletionTimestamp" not in p["metadata"]
    ]


def said(pod: str) -> str:
    return kubectl("logs", pod, "-c", "agent", "--request-timeout=5s", check=False)


def resumed(pod: str) -> tuple[int, int] | None:
    found = re.search(r"RESUMED done=(\d+) remembered=(\d+)", said(pod))
    return (int(found[1]), int(found[2])) if found else None


def last_done(pod: str) -> int:
    return max((int(n) for n in re.findall(r"^DONE (\d+)", said(pod), re.M)), default=0)


def successor(old: str) -> tuple[str, str, tuple[int, int]] | None:
    for pod, node in agents():
        if pod != old and (start := resumed(pod)):
            return pod, node, start
    return None


def ready(node: str) -> None:
    kubectl("wait", "--for=condition=Ready", f"node/{node}", f"--timeout={LIMIT}s")


def start_agent() -> tuple[str, str, tuple[int, int]]:
    manifest = (HERE.parent / "agent-pod.yaml").read_text()
    manifest = re.sub(r"ghcr\.io/tranlynhathao/carryon:\S+", "carryon:test", manifest)
    fake = 'image: python:3.13-slim\n          command: [python3, -u, -c, "$(AGENT)"]'
    env = "            - { name: CLAUDE_CONFIG_DIR, value: /home/agent/.claude }\n"
    if manifest.count("image: your-agent-image") != 1 or manifest.count(env) != 2:
        sys.exit("agent-pod.yaml is not what this test expects")
    manifest = manifest.replace("image: your-agent-image", fake)
    head, tail = manifest.rsplit(env, 1)
    script = (
        "            - name: AGENT\n"
        "              valueFrom: { configMapKeyRef: { name: agent, key: agent.py } }\n"
    )
    kubectl("apply", "-f", "-", text=head + env + script + tail)
    return until("the first pod", lambda: successor(""))


def work_until(pod: str, turn: int) -> None:
    until(f"turn {turn}", lambda: True if last_done(pod) >= turn else None)


def refusals() -> int:
    """How often the service has said 423 Locked, to a commit or to a lease."""
    service = kubectl("logs", "-l", "app=carryon", "--tail=-1", "--max-log-requests=10")
    return len(re.findall(r"operation=(?:commit|take_lease) status=423", service))


def next_after(pod: str) -> tuple[str, str, tuple[int, int]]:
    return until("a successor", lambda: successor(pod))


def take_away(how: str, pod: str, node: str) -> None:
    if how == "delete":
        kubectl("delete", "pod", pod, "--wait=false")
    elif how == "force":
        kubectl("delete", "pod", pod, "--grace-period=0", "--force", "--wait=false")
    elif how == "node":
        run("docker", "kill", node)
    else:  # the node goes silent and comes back later with its pod still running
        run("docker", "pause", node)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=random.randrange(10**6))
    args = parser.parse_args()
    random.seed(args.seed)

    pod, node, (done, _) = start_agent()
    kills = []
    for how in PLAN:
        work_until(pod, done + 2)
        time.sleep(random.uniform(0, 7))  # anywhere in a turn, its save included
        before = last_done(pod)
        start = time.monotonic()
        take_away(how, pod, node)
        new, new_node, (restored, remembered) = next_after(pod)
        kill = {
            "how": how,
            "done_before": before,
            "restored": restored,
            "turns_remembered": remembered,
            "turns_lost": max(0, before - restored),
            "seconds_to_go_on": round(time.monotonic() - start, 1),
        }
        kills.append(kill)
        if how == "node":
            run("docker", "start", node)
            ready(node)
        elif how == "cut off":
            work_until(new, restored + 1)
            refused = refusals()
            run("docker", "unpause", node)
            ready(node)
            time.sleep(20)  # the old sidecar renews its lease every 10 s
            kill["refused_once_it_was_back"] = refusals() - refused
        print(json.dumps(kill), flush=True)
        pod, node, done = new, new_node, restored

    work_until(pod, STEPS)
    time.sleep(20)  # the last turn is saved, and whoever came back has had its say
    sidecar = ["exec", pod, "-c", "sidecar", "--"]
    kubectl(*sidecar, "carryon", "restore", "@-1", "/tmp/check")
    contents = kubectl(*sidecar, "python", "-c", CHECK, "/tmp/check").strip()
    record = {
        "seed": args.seed,
        "kubernetes": json.loads(kubectl("version", "-o", "json"))["serverVersion"]["gitVersion"],
        "turns": STEPS,
        "kills": kills,
        "refused": refusals(),
        "contents": contents,
        "check": kubectl("exec", "deploy/carryon", "--", "carryon", "check", "--data").strip(),
    }
    args.out.write_text(json.dumps(record, indent=1) + "\n")
    print(json.dumps(record, indent=1))


if __name__ == "__main__":
    main()
