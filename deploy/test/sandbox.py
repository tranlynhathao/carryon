"""One agent in a Sandbox of kubernetes-sigs/agent-sandbox, kept two ways, and the same things
done to both: its pod is killed, its node is killed, and it is asked for its files of three turns
ago.

  carryon     deploy/agent-sandbox.yaml as it is: no disk of its own, restored from the store
  pvc-local   the same Sandbox without carryon, its files on a volume on the node's disk
  pvc-nfs     the same, on a volume served over the network, which outlives a node

The agent is agent.py, the stand-in that writes a file a turn. Run against the kind cluster of
kind.yaml with agent-sandbox installed; for carryon the chart and the Secret `agent`, for pvc-nfs
an NFS server at --nfs-server that exports /srv/nfs/work and /srv/nfs/home.

    python3 deploy/test/sandbox.py --keep carryon --out sandbox-carryon.json
"""

import argparse
import json
import random
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
KEEPS = ("carryon", "pvc-local", "pvc-nfs")
ALONE = 150  # seconds a lost agent is given to come back without anyone's help
LIMIT = 600


def run(*command: str, check: bool = True, text: str = "") -> str:
    done = subprocess.run(command, capture_output=True, text=True, input=text, check=False)
    if check and done.returncode:
        sys.exit(f"{' '.join(command)}: {done.stderr}")
    return done.stdout


def kubectl(*arguments: str, check: bool = True, text: str = "") -> str:
    return run("kubectl", *arguments, check=check, text=text)


def until(what: str, look, limit: float = LIMIT):  # type: ignore[no-untyped-def]
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if (found := look()) is not None:
            return found
        time.sleep(0.5)
    if limit == LIMIT:
        print(kubectl("get", "pods,nodes,pvc,pv", "-o", "wide"))
        print(kubectl("describe", "pod", "agent", check=False))
        sys.exit(f"gave up waiting for {what}")
    return None


def volumes(server: str) -> str:
    """Two volumes on the NFS server, for the claims of the Sandbox to bind to."""
    return "".join(
        f"""apiVersion: v1
kind: PersistentVolume
metadata: {{ name: {name} }}
spec:
  storageClassName: nfs
  capacity: {{ storage: 1Gi }}
  accessModes: [ReadWriteOnce]
  mountOptions: [soft, timeo=50]
  nfs: {{ server: "{server}", path: /srv/nfs/{name} }}
---
"""
        for name in ("work", "home")
    )


def manifest(keep: str) -> str:
    text = (HERE.parent / "agent-sandbox.yaml").read_text()
    text = re.sub(r"ghcr\.io/tranlynhathao/carryon:\S+", "carryon:test", text)
    fake = 'image: python:3.13-slim\n          command: [python3, -u, -c, "$(AGENT)"]'
    env = "            - { name: CODEX_HOME, value: /home/agent/.codex }\n"
    if text.count("image: your-agent-image") != 1 or text.count(env) != 2:
        sys.exit("agent-sandbox.yaml is not what this test expects")
    text = text.replace("image: your-agent-image", fake)
    head, tail = text.rsplit(env, 1)
    script = (
        "            - name: AGENT\n"
        "              valueFrom: { configMapKeyRef: { name: agent, key: agent.py } }\n"
    )
    text = head + env + script + tail
    if keep == "carryon":
        return text
    # Without carryon: the agent's container alone, its folders on volumes that stay.
    head, rest = text.split("      initContainers:\n")
    mounts = "[{ name: work, mountPath: /work }, { name: home, mountPath: /home/agent },"
    mounts += " { name: run, mountPath: /run/carryon }]"
    agents = rest.split("      containers:\n")[1].replace("*volumes", mounts)
    head = head.replace("        - { name: work, emptyDir: {} }\n", "")
    head = head.replace("        - { name: home, emptyDir: {} }\n", "")
    claims = "  volumeClaimTemplates:\n"
    for name in ("work", "home"):
        claims += f"    - metadata: {{ name: {name} }}\n      spec:\n"
        if keep == "pvc-nfs":
            claims += "        storageClassName: nfs\n"
        claims += "        accessModes: [ReadWriteOnce]\n"
        claims += "        resources: { requests: { storage: 1Gi } }\n"
    # A new volume belongs to root: without this the folder to work in would too.
    prepare = (
        "      initContainers:\n"
        "        - name: prepare\n"
        "          image: python:3.13-slim\n"
        "          command: [mkdir, -p, /work/project]\n"
        "          volumeMounts: [{ name: work, mountPath: /work }]\n"
    )
    return head + prepare + "      containers:\n" + agents + claims


def pod() -> dict | None:
    found = kubectl("get", "pod", "agent", "-o", "json", "--ignore-not-found", check=False)
    return json.loads(found) if found.strip() else None


def said() -> str:
    return kubectl("logs", "agent", "-c", "agent", "--request-timeout=5s", check=False)


def started(old: str) -> tuple[str, str, int, int] | None:
    """A new agent that has begun: its pod's id and node, the turns it found done and the pieces
    of the one that was cut off."""
    now = pod()
    if not now or now["metadata"]["uid"] == old or "deletionTimestamp" in now["metadata"]:
        return None
    if not (found := re.search(r"RESUMED done=(\d+) remembered=\d+ half=(\d+)", said())):
        return None
    return now["metadata"]["uid"], now["spec"]["nodeName"], int(found[1]), int(found[2])


def last_done() -> int:
    return max((int(n) for n in re.findall(r"^DONE (\d+)", said(), re.M)), default=0)


def look_around(why: str) -> None:
    """What the cluster says when an agent does not come back, for the log."""
    print(f"--- {why}")
    print(kubectl("get", "pods,nodes", "-o", "wide", check=False))
    print(kubectl("describe", "pod", "agent", check=False)[-2500:])
    print(said()[-600:], flush=True)


def lose(how: str, uid: str, node: str, done: int, draw: random.Random):  # type: ignore[no-untyped-def]
    until(f"turn {done + 1}", lambda: True if last_done() > done else None)
    time.sleep(draw.uniform(1, 5))  # in the next turn
    before = last_done()
    written = kubectl(
        "exec", "agent", "-c", "agent", "--", "sh", "-c",
        f"wc -l < /work/project/steps/.{before + 1}.part 2>/dev/null || echo 0",
    )  # fmt: skip
    start = time.monotonic()
    if how == "pod":
        kubectl("delete", "pod", "agent", "--grace-period=0", "--force", "--wait=false")
    else:
        run("docker", "kill", node)
    helped = "nothing"
    new = until("it alone", lambda: started(uid), ALONE)
    if new is None and how == "node":
        helped = "the pod removed by force"
        look_around("nothing came back by itself")
        kubectl(
            "delete", "pod", "agent", "--grace-period=0", "--force", "--wait=false", check=False
        )
        new = until("it once the pod is gone", lambda: started(uid), ALONE)
    if new is None and how == "node":
        helped = "the node brought back"
        look_around("still nothing with the old pod gone")
        run("docker", "start", node)
        new = until("it on the node that came back", lambda: started(uid))
    assert new, f"the agent did not come back after its {how} was killed"
    seconds = round(time.monotonic() - start, 1)
    if how == "node":
        run("docker", "start", node)
        kubectl("wait", "--for=condition=Ready", f"node/{node}", f"--timeout={LIMIT}s")
    uid, record_node, restored, half = new
    record = {
        "lost": how,
        "node": node,
        "needed": helped,
        "seconds_to_go_on": seconds,
        "turns_done_before": before,
        "turns_lost": max(0, before - restored),
        "pieces_of_the_turn_in_progress": int(written.strip() or 0),
        "of_them_still_there": half,
        "came_back_on": record_node,
    }
    print(json.dumps(record), flush=True)
    return record, uid, record_node, restored


def three_back(keep: str) -> dict[str, object]:
    """The files as they were three turns before the newest that is done."""
    if keep != "carryon":
        return {"possible": False}
    newest = last_done()
    until("its save", lambda: True if f"did step {newest}" in sidecar("carryon", "log") else None)
    wanted = f"did step {newest - 3}"
    listed = [line.split() for line in sidecar("carryon", "log").splitlines() if wanted in line]
    snapshot = next(words[1] for words in listed if " ".join(words).endswith(wanted))
    start = time.monotonic()
    sidecar("carryon", "restore", snapshot, "/tmp/back")
    seconds = round(time.monotonic() - start, 2)
    found = len(sidecar("sh", "-c", "ls /tmp/back/steps/*.txt").split())
    return {"possible": True, "seconds": seconds, "right": found == newest - 3}


def sidecar(*command: str) -> str:
    return kubectl("exec", "agent", "-c", "sidecar", "--", *command)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", choices=KEEPS, required=True)
    parser.add_argument("--times", type=int, default=5, help="each way of losing it")
    parser.add_argument("--nfs-server", default="")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    draw = random.Random(args.seed)
    if args.keep == "pvc-nfs":
        kubectl("apply", "-f", "-", text=volumes(args.nfs_server))
    start = time.monotonic()
    kubectl("apply", "-f", "-", text=manifest(args.keep))
    uid, node, done, _ = until("the first pod", lambda: started(""))
    record: dict[str, object] = {
        "keep": args.keep,
        "kubernetes": json.loads(kubectl("version", "-o", "json"))["serverVersion"]["gitVersion"],
        "agent_sandbox": "v1.0.15",
        "seconds_to_first_start": round(time.monotonic() - start, 1),
    }
    losses = []
    for how in ["pod"] * args.times + ["node"] * args.times:
        lost, uid, node, done = lose(how, uid, node, done, draw)
        losses.append(lost)
    record["losses"] = losses
    until("enough turns", lambda: True if last_done() >= done + 2 else None)
    record["three_turns_back"] = three_back(args.keep)
    if args.keep == "carryon":
        logs = kubectl("logs", "agent", "-c", "sidecar")
        saves = [float(s) for s in re.findall(r"saved a turn in ([\d.]+) s", logs)]
        record["seconds_to_save_a_turn"] = statistics.median(saves)
    args.out.write_text(json.dumps(record, indent=1) + "\n")
    print(json.dumps(record, indent=1))


if __name__ == "__main__":
    main()
