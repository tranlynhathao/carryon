"""Writes the tables of RESULTS.md from the raw results of the benchmarks.

python bench/report.py bench/results/linux-kernel-*.json
python bench/report.py bench/results/mounted-*.json
python bench/report.py bench/results/handover-*.json
python bench/report.py bench/results/kubernetes.json
python bench/report.py bench/results/stored-*.json
python bench/report.py bench/results/agent-*.json
python bench/report.py bench/results/sandbox-*.json

Each file is one run; every number shown is the median of the runs.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

TOOLS = ["carryon", "restic", "tar+zstd"]
STEPS = {
    "first": "first save",
    "edit": "5 files edited",
    "install": "dependencies installed",
    "switch": "branch switched",
    "unchanged": "nothing changed",
}
RESULTS = Path(__file__).parent / "RESULTS.md"
START_END = ("<!-- bench -->", "<!-- /bench -->")

Row = dict[str, float | str]


def size(count: float) -> str:
    if count >= 100e6:
        return f"{count / 1e6:.0f} MB"
    if count >= 1e6:
        return f"{count / 1e6:.1f} MB"
    return f"{count / 1e3:.0f} kB"


def table(head: list[str], lines: list[list[str]]) -> str:
    rows = [head, ["---", *["---:"] * (len(head) - 1)], *lines]
    return "\n".join(f"| {' | '.join(row)} |" for row in rows)


KEY = ("link", "tool", "step", "op")


def medians(runs: list[list[Row]], names: tuple[str, ...]) -> list[Row]:
    """One row for each thing measured, each of its numbers the median of the runs."""
    found: dict[tuple[object, ...], list[Row]] = {}
    for rows in runs:
        for row in rows:
            key = tuple(row[name] for name in names)
            found.setdefault(key, []).append(row)
    if odd := [key for key, rows in found.items() if len(rows) != len(runs)]:
        sys.exit(f"not every run measured {odd[:3]}")
    return [
        {
            name: statistics.median(float(r[name]) for r in rows)
            if isinstance(value, int | float)
            else value
            for name, value in rows[0].items()
            if name != "phases"
        }
        for rows in found.values()
    ]


def render(runs: list[dict[str, object]], sources: list[str]) -> str:
    rows = medians([run["rows"] for run in runs], KEY)  # type: ignore[misc]
    by = {(r["link"], r["tool"], r["step"], r["op"]): r for r in rows}
    machine: dict[str, object] = runs[0]["machine"]  # type: ignore[assignment]
    raw = links(sources)

    def one(link: str, tool: str, step: str, *ops: str) -> Row | None:
        return next((by[link, tool, step, op] for op in ops if (link, tool, step, op) in by), None)

    def saves(link: str) -> str:
        lines = []
        for step, label in STEPS.items():
            cells = [label]
            for tool in TOOLS:
                row = one(link, tool, step, "save")
                cells.append(f"{row['seconds']:.1f} s, {size(float(row['sent']))}" if row else "")
            lines.append(cells)
        return table(["save: time, bytes sent", *TOOLS], lines)

    def restores(link: str) -> str:
        wanted = [
            ("over the state before: 5 files edited", "edit", "restore"),
            ("over the state before: dependencies installed", "install", "restore"),
            ("over the state before: branch switched", "switch", "restore"),
            ("on a machine that has nothing", "unchanged", "fresh restore"),
        ]
        lines = []
        columns = ["carryon", "carryon --in-place", *TOOLS[1:]]
        for label, step, op in wanted:
            cells = [label]
            for tool in columns:
                row = one(link, tool, step, op)
                cells.append(f"{row['seconds']:.1f} s" if row else "")
            lines.append(cells)
        return table(["restore: time", *columns], lines)

    def totals() -> str:
        mine = [r for r in rows if r["link"] == "local"]
        stored = ["stored after the five saves"]
        for tool in TOOLS:
            stored.append(size(sum(float(r.get("stored", 0)) for r in mine if r["tool"] == tool)))
        lines = [stored]
        kinds = [
            (
                f"client's memory, save: {label}",
                lambda r, step=step: (r["op"], r["step"]) == ("save", step),
            )
            for step, label in STEPS.items()
        ]
        kinds.append(("client's memory, any restore", lambda r: r["op"] != "save"))
        for label, wanted in kinds:
            line = [label]
            for tool in TOOLS:  # the more of the two links
                of_tool = [float(r["peak_rss_mb"]) for r in rows if r["tool"] == tool and wanted(r)]
                line.append(f"{max(of_tool):.0f} MB")
            lines.append(line)
        return table(["", *TOOLS], lines)

    first = one("local", "carryon", "first", "save")
    assert first is not None
    parts = [
        f"The Linux kernel tree at v6.11 with its `.git`: {int(first['files']):,} files, "
        f"{size(float(first['bytes']))}. Turns: five files edited, five Python packages installed "
        "into the tree, checkout of v6.12, nothing. "
        f"Measured on a GitHub runner ({machine['processors']} processors, {machine['memory_gb']} "
        f"GB, restic {machine['restic']}, commit `{str(machine['commit'])[:7]}`). Each number is "
        f"the median of {len(runs)} runs, each on a runner of its own with all tools in one job; "
        f"raw data of the runs: {raw}.",
        "**Client to store over the runner's own loopback:**",
        saves("local"),
        restores("local"),
        "**The same over a link limited to 200 Mbit/s with 10 ms round trip:**",
        saves("200mbit"),
        restores("200mbit"),
        totals(),
        "`restic restore` changes files where they are, and so does `carryon restore "
        "--in-place`. Without it carryon builds the new tree beside the folder and swaps the two, "
        "so that a restore which is killed leaves the old tree or the new one.",
        "`tar | zstd` uploads the whole tree every time and can only restore into an empty "
        "folder, so it has no restore over an earlier state.",
    ]
    return "\n\n".join(parts)


def links(sources: list[str]) -> str:
    return ", ".join(f"[{n}]({source})" for n, source in enumerate(sources, 1))


def render_mounted(runs: list[dict[str, object]], sources: list[str]) -> str:
    rows = medians([run["rows"] for run in runs], ("link", "how"))  # type: ignore[misc]
    by = {(r["link"], r["how"]): r for r in rows}
    machine: dict[str, object] = runs[0]["machine"]  # type: ignore[assignment]
    names = {"restore": "restore all of it", "mount": "mount"}
    lines = []
    for link, label in (("local", "loopback"), ("200mbit", "200 Mbit/s, 10 ms")):
        for how, name in names.items():
            row = by[link, how]
            cells = [f"{label}: {name}"]
            for point in ("ready", "git_status", "test"):
                cells.append(f"{row[point + '_seconds']:.1f} s")
            cells.append(size(float(row["test_received"])))
            lines.append(cells)
    head = ["from asking until", "folder is there", "`git status` done", "test done", "received"]
    return "\n\n".join(
        [
            "The same kernel tree, saved once; then a machine that has nothing brings it into a "
            "folder, runs `git status` and then `tools/testing/kunit/kunit_tool_test.py`. git "
            "compares times and sizes only (`core.checkStat=minimal`, `core.trustctime=false`) in "
            "both folders. Times are counted from the start of `restore` or `mount`. A GitHub "
            f"runner ({machine['processors']} processors, {machine['memory_gb']} GB, commit "
            f"`{str(machine['commit'])[:7]}`), the median of {len(runs)} runs; raw data: "
            f"{links(sources)}.",
            table(head, lines),
        ]
    )


def render_projects(runs: list[dict[str, object]], sources: list[str]) -> str:
    lines = []
    for run, source in zip(runs, sources, strict=True):
        rows: list[Row] = run["rows"]  # type: ignore[assignment]
        stored: dict[str, float] = run["stored"]  # type: ignore[assignment]
        last = next(r for r in rows if r["op"] == "save" and r["turn"] == 30)
        name = f"[{run['project']}]({source}) {run['tag']}"
        about = f"{int(last['files']):,} files, {size(float(last['bytes']))}"
        for tool in TOOLS:
            saves = [r for r in rows if r["tool"] == tool and r["op"] == "save" and r["turn"]]
            back = next(r for r in rows if r["tool"] == tool and r["op"] == "restore")
            turn = statistics.median(float(r["seconds"]) for r in saves)
            sent = sum(float(r["sent"]) for r in saves)
            cells = [f"{turn:.2f} s", size(sent), size(stored[tool]), f"{back['seconds']:.1f} s"]
            lines.append([name if tool == TOOLS[0] else about if tool == TOOLS[1] else "", tool])
            lines[-1] += cells
    machine: dict[str, object] = runs[0]["machine"]  # type: ignore[assignment]
    head = ["project", "tool", "a turn (median)", "sent in 30", "stored after", "new machine"]
    return "\n\n".join(
        [
            "30 first-parent commits up to the tag, replayed as 30 turns after a first save, with "
            "the project's build or install after each commit where it has one (django: byte "
            "compilation). Over 200 Mbit/s, 10 ms, on a GitHub runner "
            f"({machine['processors']} processors, {machine['memory_gb']} GB, restic "
            f"{machine['restic']}, commit `{str(machine['commit'])[:7]}`), one run of each. "
            '"Stored" counts the objects and, for carryon, what the service\'s database grew by; '
            "`tar | zstd` keeps an archive of every turn. Each name links to its raw data.",
            table(head, lines),
        ]
    )


def render_handover(runs: list[dict[str, object]], sources: list[str]) -> str:
    arms = {
        "resumed": "files and conversation (`carryon resume`)",
        "files": "files only, same words",
        "retold": "files only, the job told again",
    }
    lines = []
    for run, source in zip(runs, sources, strict=True):
        after: dict[str, dict[str, object]] = run["after"]  # type: ignore[assignment]
        for arm, label in arms.items():
            calls: list[Row] = after[arm]["calls"]  # type: ignore[assignment]
            done: dict[str, bool] = after[arm]["checks"]  # type: ignore[assignment]

            def total(name: str, calls: list[Row] = calls) -> float:
                return sum(float(c[name]) for c in calls)

            agent = f"[{run['agent']}]({source})" if arm == "resumed" else ""
            cells = [agent, label, f"{sum(done.values())} of {len(done)}", f"{total('steps'):.0f}"]
            cells += [f"{total('input_tokens') / 1000:.0f}k", f"{total('output_tokens'):,.0f}"]
            lines.append([*cells, f"{total('seconds'):.0f} s"])
    head = ["agent", "the successor gets", "checks", "steps", "input tokens", "output tokens"]
    return "\n\n".join(
        [
            "`bench/handover.py`: an agent is told a job of four steps once, does two, and its "
            "folder and transcript are moved away; a successor does the other two. The checks ask "
            "for what only the job's wording says. The names and numbers in the job are drawn anew "
            "for each run, and Codex ran with a sandbox that reads only the system and its "
            "project. The second machine is another folder of the same Mac. One run of each, so "
            "the differences in tokens and time are not to be read closely; a step is what the "
            "agent itself counts, a turn of Claude Code or an item of Codex.",
            table([*head, "time"], lines),
        ]
    )


def render_kubernetes(runs: list[dict[str, object]], sources: list[str]) -> str:
    ways = {
        "delete": "`kubectl delete pod`",
        "force": "`kubectl delete pod --force --grace-period=0`",
        "node": "the node's container killed (`docker kill`)",
        "cut off": "the node silent, and back once another has taken over",
    }
    run, source = runs[0], sources[0]
    kills: list[Row] = run["kills"]  # type: ignore[assignment]
    lines = []
    for how, label in ways.items():
        of = [k for k in kills if k["how"] == how]
        seconds = [float(k["seconds_to_go_on"]) for k in of]
        least, most = f"{min(seconds):.0f}", f"{max(seconds):.0f}"
        spent = f"{most} s" if least == most else f"{least} to {most} s"
        lines.append([label, str(len(of)), f"{sum(int(k['turns_lost']) for k in of)}", spent])
    back = [int(k["refused_once_it_was_back"]) for k in kills if "refused_once_it_was_back" in k]
    refused = sum(1 for n in back if n)
    who = "each" if refused == len(back) else f"only {refused}"
    head = ["how the pod is taken", "times", "finished turns lost", "until the successor goes on"]
    return "\n\n".join(
        [
            "`deploy/test/chaos.py` on a kind cluster on a GitHub runner (Kubernetes "
            f"{run['kubernetes']}, one control plane and two workers): the service from the chart, "
            "and the pod of `deploy/agent-pod.yaml` with a stand-in for the agent that does "
            f"{run['turns']} turns of 6 s. It is taken away {len(kills)} times, at random moments "
            f"of a turn. [Raw data]({source}), one run.",
            table(head, lines),
            f"In the end: {run['contents']}. Of the {len(back)} silent pods that came back, the "
            f"service refused {who} (423 Locked). A lost node takes Kubernetes about a minute to "
            "give up, which is nearly all of its row.",
        ]
    )


def render_stored(runs: list[dict[str, object]], sources: list[str]) -> str:
    def size(x: dict[str, object], field: str) -> float:
        return sum(float(v) for v in x[field].values()) / 1e6  # type: ignore[attr-defined]

    lines = []
    over: dict[tuple[str, bool], list[float]] = {}
    took: list[float] = []
    for run, source in zip(runs, sources, strict=True):
        of = {
            (x["code"], x["sealed"], x["turns"]): x
            for x in run["runs"]  # type: ignore[attr-defined]
        }
        cells = [f"[{run['stored_project']}]({source})"]
        for sealed in (False, True):
            fresh = size(of["after", sealed, 4], "held")
            for code in ("before", "after"):
                kept = size(of[code, sealed, 30], "held_after_prune")
                over.setdefault((code, sealed), []).append(100 * (kept / fresh - 1))
                cells.append(f"{kept:.1f}")
            cells.append(f"{fresh:.1f}")
            took.append(float(of["after", sealed, 30]["gc_seconds"]))
        lines.append(cells)
    head = ["project", "0.2.0", "repacked", "saved afresh"]
    head += ["encrypted: 0.2.0", "repacked", "saved afresh"]
    commit = next(x["commit"] for x in runs[0]["runs"] if x["code"] == "before")  # type: ignore

    def span(code: str, sealed: bool) -> str:
        found = over[code, sealed]
        return f"{max(min(found), 0):.0f} to {max(found):.0f} %"

    return "\n\n".join(
        [
            "`bench/stored.py` on a GitHub runner: 30 commits of each project saved as 30 turns "
            "after a first save, without builds, then `carryon prune --keep-last 5` and "
            "`carryon gc`. MB of objects and of the database, after `VACUUM FULL`. 0.2.0 is "
            f"commit `{commit}`, whose `gc` leaves packs as they are. Saved afresh: those five "
            "states alone, as a store that never held the others.",
            table(head, lines),
            f"Left over a fresh store: {span('before', False)} with 0.2.0, {span('after', False)} "
            f"repacked; encrypted {span('before', True)} and {span('after', True)}. The service "
            "cannot open what a client encrypted, so of such a pack it can only leave out whole "
            f"frames. `gc` took at most {max(took):.1f} s here.",
        ]
    )


def render_agent(files: list[list[dict[str, object]]], sources: list[str]) -> str:
    ways = {
        "carryon": "carryon: files and conversation",
        "files": "carryon, files only",
        "told-again": "files only, the plan said again",
        "nothing": "nothing kept: the job from the start",
    }
    runs = [run for of in files for run in of]
    data = ", ".join(f"[{Path(s).stem.removeprefix('agent-')}]({s})" for s in sources)

    def middle(of: list[dict[str, object]], field: str) -> str:
        return f"{statistics.median(float(r[field]) for r in of):.0f} s" if of else "—"

    lines = []
    for way, label in ways.items():
        of = [r for r in runs if r["way"] == way]
        done = [r for r in of if r["done"]]
        again = statistics.median(float(r["turns_done_again"]) for r in of)
        cells = [label, str(len(of)), str(len(done)), f"{again:.0f}"]
        for how in ("pod", "node"):
            cells.append(middle([r for r in done if r["how"] == how], "seconds_until_back"))
        lines.append(cells)
    head = ["way of going on", "runs", "job done", "finished turns done again"]
    head += ["turn 3 done again: pod killed", "node killed"]
    ready = {how: middle([r for r in runs if r["how"] == how], "seconds_to_ready")
             for how in ("pod", "node")}  # fmt: skip
    a_turn = {
        how: statistics.median(
            float(t["seconds"])
            for r in runs
            for t in r["turns"]  # type: ignore
            if r["how"] == how and not t["stopped_at_the_limit"]
        )
        for how in ("pod", "node")
    }
    stopped = sum(int(r["turns_stopped"]) for r in runs)  # type: ignore
    hit = sum(1 for r in runs if r["turns_stopped"])
    steps = [sum(r["checks"].values()) for r in runs if not r["done"]]  # type: ignore
    missed = (
        f" The jobs not done had {min(steps)} to {max(steps)} of 4 steps right." if steps else ""
    )
    limit = (
        f" {stopped} turns, in {hit} of the runs, never ended by themselves (the model went on"
        " calling the shell) and were stopped after 240 s; those runs are judged like the others."
        if stopped
        else " No turn had to be stopped."
    )
    return "\n\n".join(
        [
            "`deploy/test/agent_chaos.py` on kind clusters on GitHub runners: Codex CLI 0.180.0 "
            "(Apache-2.0) in the pod of `deploy/agent-pod.yaml`, asking Qwen3.5 4B (Apache-2.0, "
            "Q4_K_M) served by llama.cpp on the runner's 4 processors. No key and no account. The "
            "job: four files, a turn each, from a plan of names and numbers that is said once in "
            "the first message and drawn anew for each run. While the third turn is running, the "
            "pod is force-deleted or its node's container is killed. Done means that all four "
            f"functions return what the plan asked. Raw data: {data}.",
            table(head, lines),
            f"A new pod is ready {ready['pod']} after a pod is killed and {ready['node']} after a "
            f"node (medians). The ways take turns on one cluster, the two kinds of loss on two "
            f"runners, where a turn takes {a_turn['pod']:.0f} s and {a_turn['node']:.0f} s."
            f"{missed}{limit} The job is built so "
            "that the later steps are only in the conversation, so without it they can only be "
            "guessed: what the rows show is what has to be kept, said again or done again.",
        ]
    )


def render_sandbox(runs: list[dict[str, object]], sources: list[str]) -> str:
    names = {
        "carryon": "carryon, no volume",
        "pvc-local": "volume on the node's disk",
        "pvc-nfs": "volume over the network (NFS)",
    }
    of = {str(run["keep"]): run for run in runs}
    of = {keep: of[keep] for keep in names}

    def losses(run: dict[str, object], lost: str) -> list[dict[str, object]]:
        return [loss for loss in run["losses"] if loss["lost"] == lost]  # type: ignore

    def back(run: dict[str, object], lost: str) -> str:
        helps = {"nothing": 0, "the pod removed by force": 1, "the node brought back": 2}
        after = [
            float(loss["seconds_to_go_on"]) - 150 * helps[str(loss["needed"])]
            for loss in losses(run, lost)
        ]
        return f"{statistics.median(after):.0f} s"

    def cut_off(run: dict[str, object], lost: str) -> str:
        kept = [
            (int(loss["of_them_still_there"]), int(loss["pieces_of_the_turn_in_progress"]))  # type: ignore
            for loss in losses(run, lost)
        ]
        if all(there >= written for there, written in kept):
            return "kept"
        if all(there == 0 for there, _ in kept):
            return "lost"
        return f"kept {sum(there >= written for there, written in kept)} of {len(kept)} times"

    def needed(run: dict[str, object]) -> str:
        found = sorted({str(loss["needed"]) for loss in losses(run, "node")})
        said = {"the pod removed by force": "the old pod removed by force"}
        return ", ".join(said.get(each, each) for each in found)

    def earlier(run: dict[str, object]) -> str:
        back3 = run["three_turns_back"]
        return f"{back3['seconds']} s" if back3["possible"] else "not kept"  # type: ignore

    rows = [
        ("first start", lambda r: f"{r['seconds_to_first_start']} s"),
        ("pod killed: agent working again", lambda r: back(r, "pod")),
        ("pod killed: files of the turn in progress", lambda r: cut_off(r, "pod")),
        ("node killed: what somebody had to do", needed),
        ("node killed: agent working again, after that", lambda r: back(r, "node")),
        ("node killed: files of the turn in progress", lambda r: cut_off(r, "node")),
        (
            "finished turns lost, all ten kills",
            lambda r: str(sum(int(loss["turns_lost"]) for loss in r["losses"])),
        ),
        ("files as they were three turns ago", earlier),
    ]
    head = ["", *(names[keep] for keep in of)]
    lines = [[label, *(str(cell(run)) for run in of.values())] for label, cell in rows]
    one = of["carryon"]
    data = ", ".join(f"[{Path(s).stem.removeprefix('sandbox-')}]({s})" for s in sources)
    return "\n\n".join(
        [
            f"`deploy/test/sandbox.py`, kind with Kubernetes {one['kubernetes']} and agent-sandbox "
            f"{one['agent_sandbox']} on GitHub runners: one `Sandbox` running the stand-in agent "
            "(a file a turn), its pod killed 5 times and then its node 5 times, always in the "
            "middle of a turn; medians. The test gives a lost agent 150 s to come back by itself "
            "before it helps. The NFS server is on the runner, outside the cluster, so no kill "
            f"touches it. Raw data: {data}.",
            table(head, lines),
            "A volume on the network keeps what carryon drops when a node is lost, the files of "
            "the turn in progress, it needs no service or database, and it keeps the whole disk, "
            "not only the work folder. A volume on the node's disk keeps everything too, but only "
            "if that node returns. carryon needs no volume, lets the pod start on any node, and "
            f"keeps every turn: saving one took {one['seconds_to_save_a_turn']} s. Not measured: "
            "a cloud block volume, which has to be detached from the lost node before another "
            "can attach it, and volume snapshots, which can give a volume a history.",
        ]
    )


def main() -> None:
    sources = [Path(name) for name in sys.argv[1:]]
    runs = [json.loads(source.read_text()) for source in sources]
    here = [source.resolve().relative_to(RESULTS.parent.resolve()).as_posix() for source in sources]
    if isinstance(runs[0], list):
        (start, end), how = ("<!-- agent -->", "<!-- /agent -->"), render_agent
    elif "keep" in runs[0]:
        (start, end), how = ("<!-- sandbox -->", "<!-- /sandbox -->"), render_sandbox
    elif "stored_project" in runs[0]:
        (start, end), how = ("<!-- stored -->", "<!-- /stored -->"), render_stored
    elif "kills" in runs[0]:
        (start, end), how = ("<!-- kubernetes -->", "<!-- /kubernetes -->"), render_kubernetes
    elif "agent" in runs[0]:
        (start, end), how = ("<!-- handover -->", "<!-- /handover -->"), render_handover
    elif "project" in runs[0]:
        (start, end), how = ("<!-- projects -->", "<!-- /projects -->"), render_projects
    elif "how" in runs[0]["rows"][0]:  # type: ignore[index]
        (start, end), how = ("<!-- mount -->", "<!-- /mount -->"), render_mounted
    else:
        (start, end), how = START_END, render
    text = how(runs, here)
    before, rest = RESULTS.read_text().split(start)
    after = rest.split(end)[1]
    RESULTS.write_text(f"{before}{start}\n\n{text}\n\n{end}{after}")


if __name__ == "__main__":
    main()
