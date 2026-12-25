# carryon

[![ci](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml/badge.svg)](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml)

AI agents work in machines that are thrown away. carryon saves the files of an agent's workspace after each turn and restores them on another machine, sending only what changed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/demo-dark.gif">
  <img alt="A recorded session: machine A saves three turns into the store and is then lost; machine B restores the folder byte for byte and carries on, and its first turn sends 6.3 kB." src="docs/demo-light.gif" width="960">
</picture>

## Try it in a minute

With Docker and [uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/tranlynhathao/carryon && cd carryon
docker compose up -d --wait   # Postgres and SeaweedFS, on the loopback interface only
demo/try.sh                   # save, lose the folder, restore it elsewhere, carry on
```

It runs the story above against the real service and checks every byte; `docker compose down` stops the services. [`demo/index.html`](demo/index.html), opened from a clone, is the picture step by step and needs nothing.

## How it works

![A save and a restore: the client asks the service which chunks are missing, sends only new packs straight to the object store through signed URLs, then commits the snapshot; a restore builds the new tree beside the folder and swaps it in.](docs/diagrams/architecture.svg)

Files are cut into chunks where their content says so (in Rust, with a Python version that defines the result), each file is read once while new chunks are packed, compressed and uploaded, and a small service keeps snapshots in Postgres. Packs go straight between the client and an S3 store.

## What it does

- **Turns.** Every save has a parent and a note. `log`, `diff`, `restore @3` to go back, `fork` to branch a workspace into several that share their chunks. Manifests travel as differences from the parent.
- **The same files back.** Symbolic and hard links, modes, times, empty folders, sparse files and names that are not text. Property tests save random trees and compare what returns.
- **All or nothing.** A restore builds the new tree beside the folder and swaps it in with one rename: killed half-way, it leaves the old tree or the new one.
- **Untrusted workspaces.** A snapshot cannot write outside its folder, sizes are bounded by client and service, chunks are checked against their BLAKE3 hash, and deduplication is kept apart per tenant, so nobody learns what another stores.
- **Concurrency.** One save or restore of a folder at a time. Garbage collection leaves alone what a running save relies on.
- **Optional encryption.** With `CARRYON_SECRET` set (`carryon keygen`), contents and names are encrypted before they leave the machine. The store still sees the number and sizes of chunks and which snapshots share them, and could hand back another of your snapshots unnoticed.

## Measured

In short, against restic:

- **Saves** with the store close by are quicker on every turn and send less.
- **Restores** take about as long, although carryon builds a whole new tree so that a killed restore does no harm. `restore --in-place` changes files where they are, as restic does, and is quicker on every turn measured.
- **Behind on a slow link.** Over 200 Mbit/s the first save takes 2 s longer (32 s against 30 s) and the save after installing packages 1 s longer, although carryon sends less. Of the 32 s, the uploads and the requests between them take 30 and the commit of the snapshot 1.4.
- **Behind on memory in later saves**, about 370 MB against 180 MB: the client holds the index of the old tree and the manifests of the old and the new one, to send only their difference. A first save and a restore stay below restic.

<!-- bench -->

The Linux kernel tree at v6.11 with its `.git`: 85,823 files, 1847 MB. Turns: five files edited, five Python packages installed into the tree, checkout of v6.12, nothing. Measured on a GitHub runner (4 processors, 17 GB, restic 0.17.3, commit `7a29066`). Each number is the median of 3 runs, each on a runner of its own with all tools in one job; raw data of the runs: [1](bench/results/linux-kernel-1.json), [2](bench/results/linux-kernel-2.json), [3](bench/results/linux-kernel-3.json).

**Client to store over the runner's own loopback:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 12.3 s, 624 MB | 13.3 s, 680 MB | 6.2 s, 592 MB |
| 5 files edited | 2.3 s, 27 kB | 2.7 s, 88 kB | 6.0 s, 592 MB |
| dependencies installed | 3.6 s, 50.7 MB | 4.2 s, 57.2 MB | 6.4 s, 639 MB |
| branch switched | 4.2 s, 81.8 MB | 5.3 s, 95.4 MB | 6.5 s, 640 MB |
| nothing changed | 1.7 s, 1 kB | 3.1 s, 13 kB | 6.3 s, 640 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 4.2 s | 2.3 s | 4.2 s |  |
| over the state before: dependencies installed | 5.5 s | 3.2 s | 5.3 s |  |
| over the state before: branch switched | 8.3 s | 5.4 s | 7.6 s |  |
| on a machine that has nothing | 9.3 s |  | 10.0 s | 8.3 s |

**The same over a link limited to 200 Mbit/s with 10 ms round trip:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 31.6 s, 626 MB | 29.5 s, 681 MB | 28.7 s, 603 MB |
| 5 files edited | 2.5 s, 27 kB | 2.9 s, 89 kB | 29.1 s, 602 MB |
| dependencies installed | 5.4 s, 51.0 MB | 4.6 s, 57.3 MB | 31.0 s, 649 MB |
| branch switched | 6.7 s, 82.3 MB | 6.6 s, 95.7 MB | 31.2 s, 650 MB |
| nothing changed | 1.9 s, 1 kB | 3.3 s, 13 kB | 31.1 s, 650 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 4.2 s | 2.4 s | 4.4 s |  |
| over the state before: dependencies installed | 7.0 s | 4.9 s | 7.7 s |  |
| over the state before: branch switched | 10.6 s | 8.1 s | 11.1 s |  |
| on a machine that has nothing | 34.2 s |  | 39.1 s | 33.9 s |

|  | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| stored after the five saves | 754 MB | 826 MB | 3096 MB |
| most memory of a client: first save | 271 MB | 308 MB | 83 MB |
| most memory of a client: later saves | 370 MB | 182 MB | 83 MB |
| most memory of a client: restores | 291 MB | 306 MB | 118 MB |

`restic restore` changes files where they are, and so does `carryon restore --in-place`. Without it carryon builds the new tree beside the folder and swaps the two, so that a restore which is killed leaves the old tree or the new one.

`tar | zstd` uploads the whole tree every time and can only restore into an empty folder, so it has no restore over an earlier state.

<!-- /bench -->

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

What a tenant may store is limited by `CARRYON_QUOTA_BYTES` for all, or for one with `carryon quota BYTES` run where the service is (packs, manifests and uploads under way all count; the store refuses an upload that is not of the size asked for).

An agent runtime calls `carryon save --note ... <folder>` from its end-of-turn hook, or uses Python:

```python
from carryon import HttpRemote, Workspace

workspace = Workspace("work", HttpRemote(url, key, "task-17"), ignore=["node_modules"])
with workspace.turn("fix the parser"):  # saves when the block ends, also on error
    agent.run()
```

Tests: `uv run pytest`, with `CARRYON_SERVICES=1` to include those against Postgres and the object store.

## What it cannot do

- Extended attributes, owners and set-id bits are not saved.
- A snapshot is not one instant across files that are being written while it is taken.
- Replacing a folder that holds files needs a file system that can swap two folders. `--in-place` does without, and then a killed restore has to be run again. A shell standing in a replaced folder has to `cd` into it again.
- There is no rate limit. Twenty clients saving at once are tested; larger loads are not. A tenant over its quota has to delete snapshots and wait for collection to get room back.

## Related work

[restic](https://restic.net) and [BorgBackup](https://www.borgbackup.org) are mature deduplicating backup programs with encryption and years of use; for backups, use them. [casync](https://github.com/systemd/casync) distributes file system images by content-defined chunks. carryon is narrower: a service with tenants in front of the object store, turns and forks as operations, and clients that never hold the store's credentials.

Apache-2.0.
