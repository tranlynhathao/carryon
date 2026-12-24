"use strict";
const { sizes, turns } = window.SESSION;
let selected = 0;
let forks = 0;

const bytes = (n) =>
  n < 1000 ? `${n} B` : n < 1e6 ? `${(n / 1e3).toFixed(1)} kB` : `${(n / 1e6).toFixed(2)} MB`;

const make = (tag, text, name) => {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (name) node.className = name;
  return node;
};

const number = (turn) => turns.indexOf(turn) + 1;

function history() {
  const branches = [...new Set(turns.map((t) => t.workspace))];
  document.getElementById("turns").replaceChildren(
    ...turns.map((turn, i) => {
      const button = make("button");
      button.type = "button";
      button.setAttribute("aria-current", i === selected);
      button.style.setProperty("--branch", branches.indexOf(turn.workspace));
      const parent = turns.find((t) => t.id === turn.parent);
      button.append(
        make("span", `${i + 1}`, "dot"),
        make("strong", turn.note),
        make("small", `${turn.workspace}${parent ? `, after ${number(parent)}` : ""} · ${bytes(turn.sent)} sent`),
      );
      button.addEventListener("click", () => show(i));
      const item = make("li");
      item.append(button);
      return item;
    }),
  );
}

function figures(turn) {
  const stored = new Set(turns.slice(0, selected + 1).flatMap((t) => t.new));
  const total = turn.files.reduce((sum, f) => sum + f[1], 0);
  return [
    ["in the workspace", `${turn.files.length} files, ${bytes(total)}`],
    ["chunks sent", `${turn.new.length} of ${new Set(turn.files.flatMap((f) => f[2])).size}`],
    ["bytes sent: packs + manifest", `${bytes(turn.sent)} + ${bytes(turn.manifest)}`],
    ["whole tree with zstd, for scale", bytes(turn.whole)],
    ["chunks in the store so far", bytes([...stored].reduce((sum, c) => sum + sizes[c], 0))],
  ];
}

function show(index) {
  selected = index;
  const turn = turns[index];
  const sent = new Set(turn.new);
  document.getElementById("note").textContent = `Turn ${index + 1}: ${turn.note}`;
  document.getElementById("numbers").replaceChildren(
    ...figures(turn).map(([name, value]) => {
      const box = make("div");
      box.append(make("dt", name), make("dd", value));
      return box;
    }),
  );
  const files = [...turn.files].sort(
    (a, b) => b[2].some((c) => sent.has(c)) - a[2].some((c) => sent.has(c)) || b[1] - a[1],
  );
  document.getElementById("files").replaceChildren(
    ...files.map(([path, size, chunks]) => {
      const item = make("li");
      const bar = make("span", "", "bar");
      for (const c of chunks) {
        const block = make("span", "", sent.has(c) ? "chunk new" : "chunk");
        block.style.flexGrow = sizes[c];
        block.title = `${bytes(sizes[c])}, ${sent.has(c) ? "sent now" : "already stored"}`;
        bar.append(block);
      }
      item.append(make("code", path), make("small", bytes(size)), bar);
      return item;
    }),
  );
  history();
}

// A fork commits the same tree under another workspace: nothing is uploaded.
document.getElementById("fork").addEventListener("click", () => {
  const from = turns[selected];
  forks += 1;
  turns.push({
    ...from,
    id: `fork-${forks}`,
    parent: from.id,
    workspace: `your-fork-${forks}`,
    note: `fork from turn ${selected + 1}`,
    new: [],
    sent: 0,
  });
  show(turns.length - 1);
});

show(0);
