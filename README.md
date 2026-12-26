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

[`demo/index.html`](demo/index.html), opened from a clone, shows the same story step by step, and what a mounted folder fetches.

## With a coding agent

With the service running, install the client where the agent works and copy two files into its project:

```sh
uv tool install "carryon[mcp,native,crypto] @ https://github.com/tranlynhathao/carryon/releases/download/v0.1.0/carryon-0.1.0-py3-none-any.whl"
export CARRYON_KEY=dev-key CARRYON_SERVER=http://localhost:58090

mkdir -p your-project/.claude your-project/.codex ~/.codex

# Claude Code: save after every turn, and let the agent look back
cp examples/claude-code-settings.json your-project/.claude/settings.json
cp examples/claude-code-mcp.json your-project/.mcp.json

# Codex: the same (it asks once, under /hooks, whether to trust the hook)
cp examples/codex-hooks.json your-project/.codex/hooks.json
cat examples/codex-config.toml >> ~/.codex/config.toml
```

The hook saves the project after every turn, with the first line of the agent's answer as the note. The agent gets five tools: `log`, `diff`, `save`, `restore` and `fork`. Merge by hand where a file exists already, and add `.carryon*` to `.gitignore`.

**The conversation comes along** if the hook is `carryon hook --conversation` and `CARRYON_SECRET` holds a key from `carryon keygen`. On the next machine, with the same variables:

```sh
carryon resume project        # the newest files; prints `claude --resume …` or `codex resume …`
```

It takes the transcript of that one session and nothing else from the agent's folders, and only ever stores it encrypted, since a transcript holds whatever the agent read. In [a real run with each agent](bench/RESULTS.md#going-on-after-the-machine-is-lost), the resumed one finished a half-done job that it was told once; with the files alone it could not.

## Start before it is all there

On Linux, a snapshot can be mounted instead of restored:

```sh
sudo apt-get install fuse3     # fusermount3
uv tool install "carryon[native,crypto] @ https://github.com/tranlynhathao/carryon/releases/download/v0.1.0/carryon-0.1.0-py3-none-any.whl"

carryon mount @-1 work         # stays until `fusermount3 -u work`; the rest in another terminal
git -C work -c core.checkStat=minimal -c core.trustctime=false status
carryon save work              # reads only what changed
```

Every file is there at once; its contents are fetched when first read, and the rest follows in the background while the folder is idle, in the order the last mounted session used them. Writes stay in `.work.carryon-mount` beside the folder. A read that cannot reach the store fails with an I/O error, and a killed mount loses nothing: unmount and mount again. git must not compare inodes and change times, or it reads, and so fetches, every file.

On the Linux kernel tree (85,823 files, 1.8 GB), from asking until `git status` and one of the kernel's tests have run: **over 200 Mbit/s 9 s mounted against 29 s restoring it all**, fetching 62 MB instead of 629 MB. With the store on the same machine the two are level, 6.3 s against 6.4 s. The file system is in Rust; Python fetches what a file still misses.

## How it works

![A save and a restore: the client asks the service which chunks are missing, sends only new packs straight to the object store through signed URLs, then commits the snapshot; a restore builds the new tree beside the folder and swaps it in.](docs/diagrams/architecture.svg)

Files are cut into chunks where their content says so (in Rust, with a Python version that defines the result), each file is read once while new chunks are packed, compressed and uploaded, and a small service keeps snapshots in Postgres. Packs go straight between the client and an S3 store.

## What it does

- **Turns:** every save has a parent and a note; `log`, `diff`, `restore @3`, and `fork` into workspaces that share their chunks.
- **The same files back:** links, modes, times, empty folders, sparse files and names that are not text, checked by property tests on random trees.
- **All or nothing:** a restore builds the new tree beside the folder and swaps it in; killed half-way, it leaves the old tree or the new one.
- **Untrusted workspaces:** a snapshot cannot write outside its folder, sizes are bounded, chunks are checked against their BLAKE3 hash, and nothing is deduplicated between tenants. Each tenant has limits on storage and on requests a second (`CARRYON_QUOTA_BYTES`, `CARRYON_RATE`).
- **On Kubernetes:** a [chart](deploy/chart) for the service and a [pod](deploy/agent-pod.yaml) that restores before the agent starts and saves after each turn, under a lease so that two pods never write one workspace. [Pods and nodes killed mid-turn](bench/RESULTS.md#a-pod-or-its-node-lost-in-the-middle-of-a-turn) cost at most the turn in progress.
- **Many at once:** 200 clients saving at the same moment, on one service process or three, none failed or got another's files, also with one process of the three killed mid-save ([numbers](bench/RESULTS.md#many-clients-at-once)).
- **Optional encryption:** with `CARRYON_SECRET`, contents and names are encrypted before they leave the machine; the store still sees the number and sizes of chunks. A store or service that gives one snapshot for another, or drops or reorders what this machine has seen, is reported; a machine new to a workspace cannot tell that the newest are being kept from it.

## Measured

Against restic 0.17.3, saving and restoring the Linux kernel tree through five turns, medians of three runs:

- **Saves:** every later save is quicker and sends less, with the store close by and over 200 Mbit/s. The first save takes 28.8 s against 29.6 s over 200 Mbit/s; with the store close by both take 10.5 s.
- **Restores:** onto an empty machine 7.8 s against 9.4 s (34 s against 39 s over the slow link). Over an earlier state carryon is ahead too: after a branch switch 5.4 s against 6.4 s, and 8.2 s against 10.4 s (with the store close by, restic was quicker in one run of the three).
- **Memory:** no later save needs more than 177 MB (restic: 193 MB), but one that changes almost nothing needs 85 to 94 MB against 73 to 79 MB.

On [eight other projects](bench/RESULTS.md#an-agents-turns-on-eight-projects), 30 commits replayed as turns, a turn takes 0.3 to 0.9 s (restic 1.0 to 1.9 s), but carryon often stores more, and for a small project moved once `tar | zstd` does as well. All tables and raw runs: [bench/RESULTS.md](bench/RESULTS.md).

## Run it

From a clone; the Rust extension needs a Rust toolchain.

```sh
docker compose up -d --wait   # Postgres and SeaweedFS, on the loopback interface only
uv sync --all-extras          # leave out --all-extras to do without Rust and encryption

export DATABASE_URL=postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon
export S3_ENDPOINT=http://127.0.0.1:58334 S3_ACCESS_KEY=carryon-dev S3_SECRET_KEY=carryon-dev-secret
CARRYON_BOOTSTRAP_KEY=dev-key uv run carryon serve --port 58090
```

In another terminal, with `export CARRYON_KEY=dev-key`: `uv run carryon save path/to/workspace`, then `log`, `diff @1 @-1`, `restore @1 another/folder` or `fork @1 attempt-a attempt-b`. In Python, `Workspace(folder, HttpRemote(url, key, name)).turn(note)` saves when its block ends.

`docker compose --profile many up -d --build --wait` runs three service processes behind nginx instead. Tests: `uv run pytest`, with `CARRYON_SERVICES=1` to include those against Postgres and the object store. To operate it: `carryon check [--data]` names the snapshots that can no longer be restored and counts what nothing needs; `/metrics` answers Prometheus when `CARRYON_METRICS_KEY` is set; each request is one log line under its `X-Request-Id`. To back up, dump the database first and copy the bucket after, with no `gc` in between; bring both back and run `carryon check`.

## What it cannot do

- Extended attributes, owners and set-id bits are not saved.
- A snapshot is not one instant across files that are being written while it is taken.
- Replacing a folder that holds files needs a file system that can swap two folders. `--in-place` does without, and then a killed restore has to be run again. A shell standing in a replaced folder has to `cd` into it again.
- A tenant over its quota has to delete snapshots and wait for collection to get room back.
- `mount` needs Linux, FUSE and the Rust extension.
- A conversation is carried as the one transcript file: outputs that an agent keeps beside it are not, and an agent resumed in another folder still remembers the old paths.

## Related work

[restic](https://restic.net) and [BorgBackup](https://www.borgbackup.org) are mature deduplicating backup programs with encryption and years of use; for backups, use them. [casync](https://github.com/systemd/casync) distributes file system images by content-defined chunks. carryon is narrower: a service with tenants in front of the object store, turns and forks as operations, and clients that never hold the store's credentials.

Apache-2.0.
