"""Draws the README's animation from the record of one real run of the Kubernetes test: an agent
with an open model, its machine killed in the middle of the third turn, going on on another.

    uv run --with pillow python demo/render.py bench/results/agent-carryon-node.json

Every line of the agent's is from the record; waiting is cut out, and the times it took are shown.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
WIDTH, HEIGHT, PAD, SIZE, LINE = 960, 560, 22, 17, 24
BAR = 40
FONTS = (
    ("/System/Library/Fonts/Menlo.ttc", 0, 1),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 0, 0),
)
THEMES = {
    "light": {
        "page": "#ffffff", "bar": "#f6f8fa", "edge": "#d0d7de", "text": "#1f2328",
        "dim": "#59636e", "you": "#0550ae", "agent": "#1f2328", "code": "#8250df",
        "good": "#116329", "bad": "#b42318", "bad_bar": "#ffebe9", "good_bar": "#dafbe1",
    },
    "dark": {
        "page": "#0d1117", "bar": "#161b22", "edge": "#30363d", "text": "#e6edf3",
        "dim": "#8d96a0", "you": "#79c0ff", "agent": "#e6edf3", "code": "#d2a8ff",
        "good": "#56d364", "bad": "#ff7b72", "bad_bar": "#3c1618", "good_bar": "#12261e",
    },
}  # fmt: skip

Line = tuple[str, str]  # colour's name, text
Frame = tuple[str, str, list[Line], int]  # title, colour of the bar, lines, milliseconds


def font() -> ImageFont.FreeTypeFont:
    for path, regular, _ in FONTS:
        if Path(path).exists():
            return ImageFont.truetype(path, SIZE, index=regular)
    sys.exit("no monospace font found")


def wrapped(colour: str, mark: str, text: str, columns: int) -> list[Line]:
    out: list[Line] = []
    for number, paragraph in enumerate(text.splitlines()):
        first = mark if not number else " " * len(mark)
        out += [
            (colour, row)
            for row in textwrap.wrap(
                paragraph, columns, initial_indent=first, subsequent_indent=" " * len(mark)
            )
        ]
    return out


def typed(command: str, columns: int) -> list[Line]:
    """A shell command as the agent ran it, without the shell around it."""
    for shell in ("/usr/bin/bash -lc ", "/bin/bash -lc "):
        if command.startswith(shell):
            command = command[len(shell) + 1 : -1].replace('\\"', '"')
    rows = [row for row in command.replace("\\n", "\n").splitlines() if row.strip()]
    return [("code", ("$ " if not n else "  ") + row[: columns - 2]) for n, row in enumerate(rows)]


def frames(run: dict, columns: int) -> list[Frame]:
    messages: list[str] = run["messages"]
    turns = {(t["message"], t["after_loss"]): t for t in run["turns"]}
    first, second = run["nodes"]
    who = "Codex CLI + Qwen3.5 on Kubernetes"
    one, two = f"{who} · machine A ({first})", f"{who} · machine B ({second})"
    screen: list[Line] = []
    out: list[Frame] = []

    def show(title: str, bar: str, more: list[Line], for_ms: int) -> None:
        screen.extend(more)
        out.append((title, bar, list(screen), for_ms))

    def turn(title: str, number: int, lost: bool, hold: int) -> None:
        record = turns[number, lost]
        rows = [row for c in record["commands"] for row in typed(c, columns)]
        said = record["said"].strip().splitlines()[0]
        rows += wrapped("agent", "agent ▸ ", said, columns)
        rows += [("dim", f"        turn took {record['seconds']:.0f} s"), ("dim", "")]
        show(title, "bar", rows, hold)

    show(one, "bar", wrapped("you", "you ▸ ", messages[0], columns), 5200)
    turn(one, 1, False, 2200)
    show(one, "bar", wrapped("you", "you ▸ ", messages[1], columns), 900)
    turn(one, 2, False, 2000)
    show(one, "bar", wrapped("you", "you ▸ ", messages[2], columns), 900)
    show(one, "bar", [("dim", "agent is working on step 3 …")], 1200)
    show(one, "bad_bar", [("bad", f"✗ the machine is gone:  docker kill {first}")], 2600)

    screen.clear()
    rows = [
        ("dim", "a new pod starts on another node; carryon brings back folder and conversation:")
    ]
    for row in run["restore_said"]:
        if "files," in row or row.startswith(("the conversation is at", "cd ")):
            rows += wrapped("good", "  ", row, columns)
    rows += [("dim", f"  ready {run['seconds_to_ready']:.0f} s after the loss"), ("dim", "")]
    show(two, "good_bar", rows, 4200)
    show(two, "bar", wrapped("you", "you ▸ ", messages[2], columns), 900)
    turn(two, 3, True, 3200)
    show(two, "bar", wrapped("you", "you ▸ ", messages[3], columns), 900)
    turn(two, 4, True, 1500)
    right = sum(run["checks"].values())
    verdict = f"✓ checked: {right} of {len(run['checks'])} steps do what the plan asked"
    show(two, "good_bar", [("good", verdict)], 4000)
    return out


def draw(frame: Frame, theme: dict[str, str], face: ImageFont.FreeTypeFont) -> Image.Image:
    title, bar, lines, _ = frame
    image = Image.new("RGB", (WIDTH, HEIGHT), theme["page"])
    pen = ImageDraw.Draw(image)
    pen.rectangle((0, 0, WIDTH, BAR), fill=theme[bar])
    pen.line((0, BAR, WIDTH, BAR), fill=theme["edge"])
    pen.rectangle((0, 0, WIDTH - 1, HEIGHT - 1), outline=theme["edge"])
    pen.text((PAD, 10), title, font=face, fill=theme["text"])
    note = "real run, waits cut"
    pen.text((WIDTH - PAD - face.getlength(note), 10), note, font=face, fill=theme["dim"])
    fit = (HEIGHT - BAR - 2 * 12) // LINE
    for at, (colour, text) in enumerate(lines[-fit:]):
        pen.text((PAD, BAR + 12 + at * LINE), text, font=face, fill=theme[colour])
    return image


def main() -> None:
    runs = json.loads(Path(sys.argv[1]).read_text())
    run = next(r for r in runs if r["way"] == "carryon" and r["done"] and r["killed_mid_turn"])
    face = font()
    columns = int((WIDTH - 2 * PAD) // face.getlength("m"))
    made = frames(run, columns)
    for name, theme in THEMES.items():
        images = [draw(f, theme, face) for f in made]
        images = [i.quantize(colors=64, dither=Image.Dither.NONE) for i in images]
        target = HERE.parent / "docs" / f"demo-{name}.gif"
        images[0].save(
            target,
            save_all=True,
            append_images=images[1:],
            duration=[f[3] for f in made],
            loop=0,
            optimize=True,
        )
        seconds = sum(f[3] for f in made) / 1000
        print(f"{target}: {len(made)} frames, {seconds:.1f} s, {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
