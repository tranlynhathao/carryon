# carryon

[![ci](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml/badge.svg)](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml)

AI agents work in machines that are thrown away. carryon saves the files of an agent's workspace and restores them on another machine, sending only what changed.

Files are cut into chunks where their content says so (in Rust, with a Python version that defines the result), chunks are packed and compressed, a small service keeps snapshots in Postgres, and packs go straight between the client and an S3 store.

![How a save and a restore travel: the client asks the service which chunks are missing, sends only new packs straight to the object store through signed URLs, then commits the snapshot; restore builds a new tree and swaps it in.](docs/diagrams/architecture.svg)

## What works today

- `save` reads only files that changed and uploads only chunks the store does not hold.
- `restore` builds the new tree beside the folder and swaps it in with one rename, so a killed restore leaves the old tree or the new one.
- Chunks are checked against their BLAKE3 hash on the way back. A snapshot cannot write outside the folder it is restored to.
- Every save is a turn with a parent and a note: `log`, `diff`, `restore @3` to go back, `fork` to branch a workspace into several that share their chunks.
- Symbolic links, hard links, modes, times, empty folders, sparse files and names that are not text come back as they were.
- The size and number of files of a snapshot are bounded, by the service and again by the client.
- With `CARRYON_SECRET` set (`carryon keygen`), contents and names are encrypted before they leave the machine. The store still sees the number and sizes of chunks and which snapshots share them, and could hand back another of your snapshots unnoticed.
- Deduplication is kept apart per tenant. Garbage collection leaves alone what a running save relies on.

## Run it

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```sh
docker compose up -d --wait   # Postgres and SeaweedFS, on the loopback interface only
uv sync --all-extras          # builds the chunking extension; needs a Rust toolchain

export DATABASE_URL=postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon
export S3_ENDPOINT=http://127.0.0.1:58334 S3_ACCESS_KEY=carryon-dev S3_SECRET_KEY=carryon-dev-secret
CARRYON_BOOTSTRAP_KEY=dev-key uv run carryon serve --port 58090
```

In another terminal:

```sh
export CARRYON_KEY=dev-key
uv run carryon save path/to/workspace --note "turn 1"   # prints the snapshot's id
uv run carryon log
uv run carryon diff @1 @-1
uv run carryon restore @1 another/folder
uv run carryon fork @1 attempt-a attempt-b
```

To save after every turn of an agent, call `carryon save --note ... <folder>` from the runtime's end-of-turn hook, or from Python:

```python
from carryon import HttpRemote, Workspace

workspace = Workspace("work", HttpRemote(url, key, "task-17"), ignore=["node_modules"])
with workspace.turn("fix the parser"):  # saves when the block ends, also on error
    agent.run()
```

Tests: `uv run pytest`, and `CARRYON_SERVICES=1 uv run pytest` to include those against Postgres and the object store.

## Demo

`demo/index.html` opens in a browser without a server: a recorded session of an agent, turn by turn, showing which chunks each save had to send, with a fork. `uv run python demo/record.py` records it again.

## What it cannot do yet

- Extended attributes, owners and the set-id bits are not saved.
- A snapshot is not one instant across files that are being written while it is taken.
- Replacing a folder that holds files needs a file system that can swap two folders; `--in-place` does without, and then a killed restore has to be run again.
- No benchmark yet, so no claim about speed.

Apache-2.0.
