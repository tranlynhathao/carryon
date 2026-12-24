"""Writes the tables of README.md from the raw results of bench.py.

python bench/report.py bench/results/linux-kernel.json
"""

from __future__ import annotations

import json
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


def render(found: dict[str, object], source: str) -> str:
    rows: list[Row] = found["rows"]  # type: ignore[assignment]
    by = {(r["link"], r["tool"], r["step"], r["op"]): r for r in rows}
    machine: dict[str, object] = found["machine"]  # type: ignore[assignment]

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
        for label, step, op in wanted:
            cells = [label]
            for tool in TOOLS:
                row = one(link, tool, step, op)
                cells.append(f"{row['seconds']:.1f} s" if row else "")
            lines.append(cells)
        return table(["restore: time", *TOOLS], lines)

    def totals() -> str:
        mine = [r for r in rows if r["link"] == "local"]
        stored = ["stored after the five saves"]
        memory = ["most memory of a client"]
        for tool in TOOLS:
            of_tool = [r for r in mine if r["tool"] == tool]
            stored.append(size(sum(float(r.get("stored", 0)) for r in of_tool)))
            memory.append(f"{max(float(r['peak_rss_mb']) for r in of_tool):.0f} MB")
        return table(["", *TOOLS], [stored, memory])

    first = one("local", "carryon", "first", "save")
    assert first is not None
    parts = [
        f"The Linux kernel tree at v6.11 with its `.git`: {int(first['files']):,} files, "
        f"{size(float(first['bytes']))}. Turns: five files edited, five Python packages installed "
        "into the tree, checkout of v6.12, nothing. "
        f"Measured on a GitHub runner ({machine['processors']} processors, {machine['memory_gb']} "
        f"GB, restic {machine['restic']}, commit `{str(machine['commit'])[:7]}`); raw data in "
        f"[`{source}`]({source}). One run each, so differences of a few tenths of a second mean "
        "nothing.",
        "**Client to store over the runner's own loopback:**",
        saves("local"),
        restores("local"),
        "**The same over a link limited to 200 Mbit/s with 10 ms round trip:**",
        saves("200mbit"),
        restores("200mbit"),
        totals(),
        "`tar | zstd` uploads the whole tree every time and can only restore into an empty "
        "folder, so it has no restore over an earlier state.",
    ]
    return "\n\n".join(parts)


def main() -> None:
    source = Path(sys.argv[1])
    text = render(json.loads(source.read_text()), source.as_posix())
    before, rest = README.read_text().split(START)
    after = rest.split(END)[1]
    README.write_text(f"{before}{START}\n\n{text}\n\n{END}{after}")


if __name__ == "__main__":
    main()
