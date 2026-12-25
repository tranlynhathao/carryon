# carryon

[![ci](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml/badge.svg)](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml)

AI agents work in machines that are thrown away. carryon saves the files of an agent's workspace after each turn and restores them on another machine, sending only what changed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/demo-dark.gif">
  <img alt="A recorded session: machine A saves three turns into the store and is then lost; machine B restores the folder byte for byte and carries on, and its first turn sends 6.4 kB." src="docs/demo-light.gif" width="960">
</picture>

## Try it in a minute

With Docker and [uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/tranlynhathao/carryon && cd carryon
docker compose up -d --wait   # Postgres and SeaweedFS, on the loopback interface only
demo/try.sh                   # save, lose the folder, restore it elsewhere, carry on
```

It runs the story above against the real service and checks every byte; `docker compose down` stops the services. [`demo/index.html`](demo/index.html), opened from a clone, is the picture step by step and needs nothing.

## With a coding agent

With the service running, install the client where the agent works and copy two files into its project:

```sh
uv tool install "carryon[mcp] @ git+https://github.com/tranlynhathao/carryon"
export CARRYON_KEY=dev-key CARRYON_SERVER=http://localhost:58090

mkdir -p your-project/.claude your-project/.codex ~/.codex

# Claude Code: save after every turn, and let the agent look back
cp examples/claude-code-settings.json your-project/.claude/settings.json
cp examples/claude-code-mcp.json your-project/.mcp.json

# Codex: the same (it asks once, under /hooks, whether to trust the hook)
cp examples/codex-hooks.json your-project/.codex/hooks.json
cat examples/codex-config.toml >> ~/.codex/config.toml
```

The hook runs `carryon hook`, which saves the project with the first line of the agent's answer as the note. `carryon mcp` gives the agent five tools: `log`, `diff` (what a turn changed), `save`, `restore` (put the folder back as after a turn; what it held is saved first) and `fork` (another workspace from a turn, its files in a folder beside this one). A project is saved in the workspace of its folder's name, and keeps an index in `.carryon/`, which belongs in `.gitignore`. Merge by hand where a file exists already.

## How it works

![A save and a restore: the client asks the service which chunks are missing, sends only new packs straight to the object store through signed URLs, then commits the snapshot; a restore builds the new tree beside the folder and swaps it in.](docs/diagrams/architecture.svg)

Files are cut into chunks where their content says so (in Rust, with a Python version that defines the result), each file is read once while new chunks are packed, compressed and uploaded, and a small service keeps snapshots in Postgres. Packs go straight between the client and an S3 store.

## What it does

- **Turns.** Every save has a parent and a note. `log`, `diff`, `restore @3` to go back, `fork` to branch a workspace into several that share their chunks. Manifests travel as differences from the parent.
- **The same files back.** Symbolic and hard links, modes, times, empty folders, sparse files and names that are not text. Property tests save random trees and compare what returns.
- **All or nothing.** A restore builds the new tree beside the folder and swaps it in with one rename: killed half-way, it leaves the old tree or the new one.
- **Untrusted workspaces.** A snapshot cannot write outside its folder, sizes are bounded by client and service, chunks are checked against their BLAKE3 hash, and deduplication is kept apart per tenant, so nobody learns what another stores.
- **Many at once.** One save or restore of a folder at a time, and garbage collection leaves alone what a running save relies on. 200 clients of 20 tenants saving at the same moment (a GitHub runner, 4 processors), on one service process and on three behind nginx (`docker compose --profile many up`): none failed or got another's files. With one of the three killed in the middle of the first saves, 18 requests were sent again and every client finished. A first save of 120 files, 1.3 MB, took 4.6 s at the middle on one process and 3.3 s on three ([raw](bench/results/crowd.json), `bench/crowd.py`).
- **Limits per tenant.** `CARRYON_QUOTA_BYTES` bounds what is stored (or `carryon quota BYTES` for one tenant), `CARRYON_RATE` the requests a second. A client that is over the rate is told when to come back and does so on its own; held to 5 a second, counted in Postgres for all service processes together, the same 200 clients all got through, with a 95th percentile of 8 s for the first save.
- **Optional encryption.** With `CARRYON_SECRET` set (`carryon keygen`), contents and names are encrypted before they leave the machine. The store still sees the number and sizes of chunks and which snapshots share them, and could hand back another of your snapshots unnoticed.

## Measured

In short, against restic (medians of three runs):

- **Quicker:** every save after the first with the store close by, the save after an edit, a branch switch or nothing over 200 Mbit/s, and a restore on an empty machine. Every save sends less. `restore --in-place`, which changes files where they are as restic does, is quicker on every turn measured.
- **Behind on the first save.** Over 200 Mbit/s 30.8 s against 29.4 s. The 626 MB would take 26.0 s on a full link; uploading took 29.4 s, the link running below full here and there while files are read and packed, and the commit of the snapshot 1.2 s more. With the store close by it is 12.4 s against 11.0 s, ahead in one run of three.
- **Level or behind elsewhere:** the save after installing packages over the slow link (4.3 s both, carryon 0.1 s more in each run) and a restore of a branch switch with the store close by (8.9 s against 7.7 s).
- **Behind on memory in most later saves:** 115 to 214 MB against 73 to 180 MB. The client is a Python process that holds the index of the last save while it sends only the difference. A first save and a restore need less than restic.

<details>
<summary>All the numbers: time, bytes sent, memory, with the machine and the raw data</summary>

<!-- bench -->

The Linux kernel tree at v6.11 with its `.git`: 85,823 files, 1847 MB. Turns: five files edited, five Python packages installed into the tree, checkout of v6.12, nothing. Measured on a GitHub runner (4 processors, 16 GB, restic 0.17.3, commit `3f04222`). Each number is the median of 3 runs, each on a runner of its own with all tools in one job; raw data of the runs: [1](bench/results/linux-kernel-1.json), [2](bench/results/linux-kernel-2.json), [3](bench/results/linux-kernel-3.json).

**Client to store over the runner's own loopback:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 12.4 s, 623 MB | 11.0 s, 678 MB | 5.4 s, 593 MB |
| 5 files edited | 2.2 s, 27 kB | 2.6 s, 88 kB | 5.0 s, 595 MB |
| dependencies installed | 3.6 s, 50.7 MB | 3.8 s, 57.2 MB | 6.2 s, 638 MB |
| branch switched | 4.2 s, 81.8 MB | 4.6 s, 95.4 MB | 5.7 s, 641 MB |
| nothing changed | 1.9 s, 1 kB | 3.0 s, 13 kB | 5.7 s, 640 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 5.3 s | 2.5 s | 5.2 s |  |
| over the state before: dependencies installed | 6.4 s | 3.4 s | 6.4 s |  |
| over the state before: branch switched | 8.9 s | 5.6 s | 7.7 s |  |
| on a machine that has nothing | 9.1 s |  | 10.9 s | 9.2 s |

**The same over a link limited to 200 Mbit/s with 10 ms round trip:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 30.8 s, 626 MB | 29.4 s, 681 MB | 28.2 s, 603 MB |
| 5 files edited | 2.3 s, 27 kB | 2.8 s, 89 kB | 28.1 s, 603 MB |
| dependencies installed | 4.3 s, 50.8 MB | 4.3 s, 57.3 MB | 30.4 s, 649 MB |
| branch switched | 6.0 s, 82.1 MB | 7.0 s, 95.6 MB | 30.5 s, 651 MB |
| nothing changed | 1.8 s, 1 kB | 3.3 s, 13 kB | 30.6 s, 651 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 5.0 s | 2.7 s | 5.2 s |  |
| over the state before: dependencies installed | 7.9 s | 5.1 s | 8.9 s |  |
| over the state before: branch switched | 11.8 s | 8.6 s | 13.6 s |  |
| on a machine that has nothing | 34.3 s |  | 39.8 s | 34.1 s |

|  | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| stored after the five saves | 755 MB | 826 MB | 3097 MB |
| client's memory, save: first save | 246 MB | 307 MB | 83 MB |
| client's memory, save: 5 files edited | 115 MB | 73 MB | 83 MB |
| client's memory, save: dependencies installed | 179 MB | 180 MB | 83 MB |
| client's memory, save: branch switched | 214 MB | 151 MB | 83 MB |
| client's memory, save: nothing changed | 130 MB | 78 MB | 83 MB |
| client's memory, any restore | 290 MB | 297 MB | 118 MB |

`restic restore` changes files where they are, and so does `carryon restore --in-place`. Without it carryon builds the new tree beside the folder and swaps the two, so that a restore which is killed leaves the old tree or the new one.

`tar | zstd` uploads the whole tree every time and can only restore into an empty folder, so it has no restore over an earlier state.

<!-- /bench -->

</details>

To repeat it: run the `benchmark` workflow, or on Linux with Docker, restic and sudo, `uv run python bench/bench.py --out bench.json`.

## Run it

For the full client, with cutting in Rust and encryption, add a Rust toolchain.

```sh
docker compose up -d --wait   # Postgres and SeaweedFS, on the loopback interface only
uv sync --all-extras          # leave out --all-extras to do without Rust and encryption

export DATABASE_URL=postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon
export S3_ENDPOINT=http://127.0.0.1:58334 S3_ACCESS_KEY=carryon-dev S3_SECRET_KEY=carryon-dev-secret
CARRYON_BOOTSTRAP_KEY=dev-key uv run carryon serve --port 58090
```

In another terminal:

```sh
export CARRYON_KEY=dev-key
uv run carryon save path/to/workspace --note "turn 1"    # prints the snapshot's id
uv run carryon log
uv run carryon diff @1 @-1
uv run carryon restore @1 another/folder
uv run carryon fork @1 attempt-a attempt-b
```

Other agent runtimes call `carryon save --note ... <folder>` at the end of a turn. In Python, `Workspace(folder, HttpRemote(url, key, name)).turn(note)` saves when its block ends, also on error.

Tests: `uv run pytest`, with `CARRYON_SERVICES=1` to include those against Postgres and the object store.

## What it cannot do

- Extended attributes, owners and set-id bits are not saved.
- A snapshot is not one instant across files that are being written while it is taken.
- Replacing a folder that holds files needs a file system that can swap two folders. `--in-place` does without, and then a killed restore has to be run again. A shell standing in a replaced folder has to `cd` into it again.
- A tenant over its quota has to delete snapshots and wait for collection to get room back.
- The hook has been run in a real Claude Code session; under Codex it is tested with the documented input only.

## Related work

[restic](https://restic.net) and [BorgBackup](https://www.borgbackup.org) are mature deduplicating backup programs with encryption and years of use; for backups, use them. [casync](https://github.com/systemd/casync) distributes file system images by content-defined chunks. carryon is narrower: a service with tenants in front of the object store, turns and forks as operations, and clients that never hold the store's credentials.

Apache-2.0.
