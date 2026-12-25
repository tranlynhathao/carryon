"""Writes the tables of README.md from the raw results of bench.py.

python bench/report.py bench/results/linux-kernel-*.json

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
README = Path(__file__).parent.parent / "README.md"
START, END = "<!-- bench -->", "<!-- /bench -->"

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


def medians(runs: list[list[Row]]) -> list[Row]:
    """One row for each thing measured, each of its numbers the median of the runs."""
    found: dict[tuple[object, ...], list[Row]] = {}
    for rows in runs:
        for row in rows:
            key = (row["link"], row["tool"], row["step"], row["op"])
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
    rows = medians([run["rows"] for run in runs])  # type: ignore[misc]
    by = {(r["link"], r["tool"], r["step"], r["op"]): r for r in rows}
    machine: dict[str, object] = runs[0]["machine"]  # type: ignore[assignment]
    raw = ", ".join(f"[{n}]({source})" for n, source in enumerate(sources, 1))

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


def main() -> None:
    sources = [Path(name) for name in sys.argv[1:]]
    runs = [json.loads(source.read_text()) for source in sources]
    text = render(runs, [source.as_posix() for source in sources])
    before, rest = README.read_text().split(START)
    after = rest.split(END)[1]
    README.write_text(f"{before}{START}\n\n{text}\n\n{END}{after}")


if __name__ == "__main__":
    main()
