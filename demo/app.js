"use strict";
const { sizes, turns, move } = window.SESSION;
const PACE = 1400;
const still = matchMedia("(prefers-reduced-motion: reduce)");

const bytes = (n) =>
  n < 1000 ? `${n} B` : n < 1e6 ? `${(n / 1e3).toFixed(n < 1e4 ? 1 : 0)} kB` : `${(n / 1e6).toFixed(2)} MB`;
const percent = (part, whole) => {
  const p = (100 * part) / whole;
  return `${p < 1 ? p.toFixed(1) : p.toFixed(0)} %`;
};
const make = (tag, text, name) => {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (name) node.className = name;
  return node;
};
const $ = (selector) => document.querySelector(selector);
const pane = (machine) => $(`[data-machine="${machine}"]`);

const moved = turns.slice(move.after);
const sum = (list, value) => list.reduce((total, item) => total + value(item), 0);
const steps = [
  ...turns.slice(0, move.after).map((turn) => ({ kind: "save", turn })),
  { kind: "lost" },
  { kind: "restore" },
  ...moved.map((turn) => ({ kind: "save", turn })),
  { kind: "sum" },
];

// What a step says: the line in a machine's log, the number in large type and a sentence.
function tell(step) {
  const { kind, turn } = step;
  if (kind === "lost") {
    return {
      big: "Machine A is gone",
      say: "Disk and all. What it saved after each turn is in the store.",
      label: "machine A is lost",
    };
  }
  if (kind === "restore") {
    return {
      machine: "B",
      command: `carryon restore ${move.snapshot.slice(0, 8)} task`,
      done: `${move.files} files, byte for byte`,
      big: `${move.files} files back`,
      say: `Machine B started empty, so it fetched ${bytes(move.fetched)} and has the folder exactly as A left it.`,
      label: "machine B restores the folder",
    };
  }
  if (kind === "sum") {
    const sent = sum(moved, (t) => t.sent + t.manifest);
    const whole = sum(moved, (t) => t.whole);
    return {
      big: `${bytes(sent)} sent after the move`,
      say: `Three turns on machine B. A compressed copy of the whole folder after each would have been ${bytes(whole)}.`,
      label: "the sum",
    };
  }
  const first = turn === turns[0];
  return {
    machine: turn.machine,
    command: `carryon save --note "${turn.note}"`,
    done: `${bytes(turn.sent + turn.manifest)} sent`,
    big: `${bytes(turn.sent + turn.manifest)} sent`,
    say: first
      ? `The first save sends everything: ${turn.note}.`
      : `“${turn.note}”: ${percent(turn.sent + turn.manifest, turn.whole)} of the ${bytes(turn.whole)} a compressed copy of the folder takes.`,
    label: `machine ${turn.machine} saves: ${turn.note}`,
  };
}

const blocks = sizes.map((size) => {
  const block = make("span", "", "chunk");
  // Width follows size; the smallest chunks stay visible.
  block.style.width = `max(6px, ${(100 * size) / Math.max(...sizes)}%)`;
  block.title = bytes(size);
  return block;
});
$("#wall").append(...blocks);

let at = 0;
let timer = 0;

function show(n, animate) {
  at = Math.min(Math.max(n, 1), steps.length);
  const done = steps.slice(0, at);
  const step = done[at - 1];
  const stored = new Set(done.flatMap((s) => (s.kind === "save" ? s.turn.new : [])));
  const restored = new Set(turns[move.after - 1].files.flatMap((f) => f[2]));

  blocks.forEach((block, i) => {
    block.hidden = !stored.has(i);
    block.classList.toggle("sent", step.kind === "save" && step.turn.new.includes(i));
    block.classList.toggle("fetched", step.kind === "restore" && restored.has(i));
  });
  $("#held").textContent = `${stored.size} chunks`;

  const lost = done.some((s) => s.kind === "lost");
  const arrived = done.some((s) => s.kind === "restore");
  for (const machine of ["A", "B"]) {
    const lines = done.map(tell).filter((t) => t.machine === machine);
    pane(machine).querySelector(".log").replaceChildren(
      ...lines.map((t, i) => {
        const item = make("li", "", i === lines.length - 1 && tell(step).command === t.command ? "fresh" : "");
        item.append(make("code", t.command), make("span", `✓ ${t.done}`));
        return item;
      }),
    );
    const gone = machine === "A" && lost;
    const waiting = machine === "B" && !arrived;
    pane(machine).classList.toggle("gone", gone);
    pane(machine).classList.toggle("waiting", waiting);
    pane(machine).querySelector(".status").textContent = gone ? "lost" : waiting ? "empty" : "working";
  }

  const said = tell(step);
  $("#big").textContent = said.big;
  $("#say").textContent = said.say;
  [...$("#steps").children].forEach((item, i) => {
    item.firstChild.setAttribute("aria-current", i === at - 1 ? "step" : "false");
    item.firstChild.classList.toggle("past", i < at);
  });
  if (animate && step.kind === "save") travel(pane(step.turn.machine), $(".store"), bytes(step.turn.sent + step.turn.manifest), "sent");
  if (animate && step.kind === "restore") travel($(".store"), pane("B"), bytes(move.fetched), "fetched");
}

// A packet that crosses from one part of the picture to another.
function travel(from, to, text, kind) {
  if (still.matches) return;
  const stage = $(".stage");
  const origin = stage.getBoundingClientRect();
  const centre = (node) => {
    const box = node.getBoundingClientRect();
    return [box.left + box.width / 2 - origin.left, box.top + box.height / 2 - origin.top];
  };
  const packet = make("span", text, `packet ${kind}`);
  stage.append(packet);
  const [[x0, y0], [x1, y1]] = [centre(from), centre(to)];
  const place = (x, y) => `translate(${x}px, ${y}px) translate(-50%, -50%)`;
  packet.animate(
    [
      { transform: place(x0, y0), opacity: 0 },
      { opacity: 1, offset: 0.15 },
      { opacity: 1, offset: 0.85 },
      { transform: place(x1, y1), opacity: 0 },
    ],
    { duration: 900, easing: "ease-in-out", fill: "both" },
  ).finished.then(() => packet.remove());
}

function stop(label) {
  clearTimeout(timer);
  timer = 0;
  $("#play").textContent = label;
}

function play() {
  $("#play").textContent = "Pause";
  timer = setTimeout(() => {
    show(at + 1, true);
    if (at === steps.length) stop("Replay");
    else play();
  }, PACE);
}

$("#steps").append(
  ...steps.map((step, i) => {
    const button = make("button");
    button.type = "button";
    button.setAttribute("aria-label", `Step ${i + 1}: ${tell(step).label}`);
    button.title = tell(step).label;
    button.addEventListener("click", () => {
      stop("Play");
      show(i + 1, true);
    });
    const item = make("li");
    item.append(button);
    return item;
  }),
);
$("#play").addEventListener("click", () => {
  if (timer) return stop("Play");
  if (at === steps.length) show(1, true);
  play();
});
for (const [id, by] of [["#back", -1], ["#next", 1]]) {
  $(id).addEventListener("click", () => {
    stop("Play");
    show(at + by, by > 0);
  });
}

// The detail below: every file of a turn, chunk by chunk.
function detail(index) {
  const turn = turns[index];
  const sent = new Set(turn.new);
  [...$("#tabs").children].forEach((b, i) => b.setAttribute("aria-pressed", i === index));
  $("#numbers").textContent =
    `Machine ${turn.machine}, “${turn.note}”: ${turn.new.length} ${turn.new.length === 1 ? "chunk" : "chunks"} and ${bytes(turn.sent)} of packs, ` +
    `plus ${bytes(turn.manifest)} of manifest. The folder has ${turn.files.length} files.`;
  const travelled = (file) => file[2].some((c) => sent.has(c));
  const files = [...turn.files].sort((a, b) => travelled(b) - travelled(a) || b[1] - a[1]);
  $("#files").replaceChildren(
    ...files.map(([path, size, chunks]) => {
      const item = make("li");
      const bar = make("span", "", "bar");
      for (const c of chunks) {
        const block = make("span", "", sent.has(c) ? "chunk sent" : "chunk");
        block.style.flexGrow = sizes[c];
        block.title = `${bytes(sizes[c])}, ${sent.has(c) ? "sent in this turn" : "stored already"}`;
        bar.append(block);
      }
      item.append(make("code", path), make("small", bytes(size)), bar);
      return item;
    }),
  );
}
$("#tabs").append(
  ...turns.map((turn, i) => {
    const button = make("button", `${turn.machine} · ${turn.note}`);
    button.type = "button";
    button.addEventListener("click", () => detail(i));
    return button;
  }),
);
detail(move.after);

// A mounted folder: what had arrived after each command.
const { files: mounted, steps: commands } = window.MOUNT;
$("#mounted").append(
  ...commands.map((step) => {
    const item = make("li");
    const bar = make("span", "", "bar");
    bar.setAttribute("role", "img");
    bar.setAttribute("aria-label", `${step.whole.length} of ${mounted.length} files have arrived`);
    bar.append(
      ...mounted.map(([path, size], n) => {
        const state = step.whole.includes(n) ? "arrived" : step.part.includes(n) ? "partly" : "waiting";
        const cell = make("span", "", `cell ${state}`);
        cell.style.flexGrow = Math.sqrt(size);
        cell.title = `${path}, ${bytes(size)}`;
        return cell;
      }),
    );
    item.append(make("code", step.command), make("small", `${bytes(step.fetched)} fetched`), make("span", step.said, "said"), bar);
    return item;
  }),
);

if (still.matches) {
  show(steps.length, false);
  $("#play").textContent = "Replay";
} else {
  show(1, true);
  play();
}
