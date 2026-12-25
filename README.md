# carryon

[![ci](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml/badge.svg)](https://github.com/tranlynhathao/carryon/actions/workflows/ci.yml)

AI agents work in machines that are thrown away. carryon saves the files of an agent's workspace after each turn and restores them on another machine, sending only what changed.

![A save and a restore: the client asks the service which chunks are missing, sends only new packs straight to the object store through signed URLs, then commits the snapshot; a restore builds the new tree beside the folder and swaps it in.](docs/diagrams/architecture.svg)

Files are cut into chunks where their content says so (in Rust, with a Python version that defines the result), chunks are packed and compressed, and a small service keeps snapshots in Postgres. Packs go straight between the client and an S3 store.

## What it does

- **Turns.** Every save has a parent and a note. `log`, `diff`, `restore @3` to go back, `fork` to branch a workspace into several that share their chunks. Manifests travel as differences from the parent.
- **The same files back.** Symbolic and hard links, modes, times, empty folders, sparse files and names that are not text. Property tests save random trees and compare what returns.
- **All or nothing.** A restore builds the new tree beside the folder and swaps it in with one rename: killed half-way, it leaves the old tree or the new one.
- **Untrusted workspaces.** A snapshot cannot write outside its folder, sizes are bounded by client and service, chunks are checked against their BLAKE3 hash, and deduplication is kept apart per tenant, so nobody learns what another stores.
- **Concurrency.** One save or restore of a folder at a time. Garbage collection leaves alone what a running save relies on.
- **Optional encryption.** With `CARRYON_SECRET` set (`carryon keygen`), contents and names are encrypted before they leave the machine. The store still sees the number and sizes of chunks and which snapshots share them, and could hand back another of your snapshots unnoticed.

## Measured

In short: when a turn changes little, a save is quicker than restic's and sends less. carryon is slower at the first save and uses close to three times the memory, and its restores over an earlier state are slower, partly because it builds a whole new tree so that a killed restore does no harm.

<!-- bench -->

The Linux kernel tree at v6.11 with its `.git`: 85,823 files, 1847 MB. Turns: five files edited, five Python packages installed into the tree, checkout of v6.12, nothing. Measured on a GitHub runner (4 processors, 17 GB, restic 0.17.3, commit `be9a329`); raw data in [`bench/results/linux-kernel.json`](bench/results/linux-kernel.json). One run each, so differences of a few tenths of a second mean nothing.

**Client to store over the runner's own loopback:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 24.0 s, 625 MB | 13.4 s, 681 MB | 6.3 s, 594 MB |
| 5 files edited | 2.3 s, 27 kB | 3.1 s, 88 kB | 6.1 s, 593 MB |
| dependencies installed | 5.0 s, 50.7 MB | 4.6 s, 57.2 MB | 6.7 s, 639 MB |
| branch switched | 6.6 s, 83.2 MB | 5.5 s, 95.4 MB | 6.9 s, 641 MB |
| nothing changed | 2.1 s, 1 kB | 3.7 s, 13 kB | 6.7 s, 641 MB |

| restore: time | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| over the state before: 5 files edited | 7.3 s | 5.6 s |  |
| over the state before: dependencies installed | 9.1 s | 7.5 s |  |
| over the state before: branch switched | 11.9 s | 7.6 s |  |
| on a machine that has nothing | 17.4 s | 13.0 s | 9.9 s |

**The same over a link limited to 200 Mbit/s with 10 ms round trip:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 41.9 s, 630 MB | 29.6 s, 682 MB | 29.2 s, 603 MB |
| 5 files edited | 2.4 s, 27 kB | 3.4 s, 90 kB | 29.2 s, 603 MB |
| dependencies installed | 6.6 s, 51.2 MB | 5.2 s, 57.3 MB | 31.9 s, 650 MB |
| branch switched | 9.0 s, 82.8 MB | 6.9 s, 95.7 MB | 31.7 s, 651 MB |
| nothing changed | 2.0 s, 1 kB | 3.9 s, 13 kB | 31.7 s, 651 MB |

| restore: time | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| over the state before: 5 files edited | 7.3 s | 6.1 s |  |
| over the state before: dependencies installed | 10.4 s | 9.7 s |  |
| over the state before: branch switched | 13.9 s | 10.9 s |  |
| on a machine that has nothing | 35.1 s | 41.6 s | 34.1 s |

|  | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| stored after the five saves | 755 MB | 826 MB | 3097 MB |
| most memory of a client | 836 MB | 303 MB | 133 MB |

`tar | zstd` uploads the whole tree every time and can only restore into an empty folder, so it has no restore over an earlier state.

<!-- /bench -->

To repeat it: run the `benchmark` workflow, or on Linux with Docker, restic and sudo, `uv run python bench/bench.py --out bench.json`.

## Run it

Needs [uv](https://docs.astral.sh/uv/), Docker and a Rust toolchain.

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

Tests: `uv run pytest`, with `CARRYON_SERVICES=1` to include those against Postgres and the object store. `demo/index.html` opens in a browser without a server: a recorded session, turn by turn, showing which chunks each save had to send.

## What it cannot do

- Extended attributes, owners and set-id bits are not saved.
- A snapshot is not one instant across files that are being written while it is taken.
- Replacing a folder that holds files needs a file system that can swap two folders. `--in-place` does without, and then a killed restore has to be run again. A shell standing in a replaced folder has to `cd` into it again.
- There is no rate limit. Twenty clients saving at once are tested; larger loads are not. A tenant over its quota has to delete snapshots and wait for collection to get room back.

## Related work

[restic](https://restic.net) and [BorgBackup](https://www.borgbackup.org) are mature deduplicating backup programs with encryption and years of use; for backups, use them. [casync](https://github.com/systemd/casync) distributes file system images by content-defined chunks. carryon is narrower: a service with tenants in front of the object store, turns and forks as operations, and clients that never hold the store's credentials.

Apache-2.0.
