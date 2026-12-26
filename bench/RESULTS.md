# Measurements

## Going on after the machine is lost

<!-- handover -->

`bench/handover.py`: an agent is told a job of four steps once, does two, and its folder and transcript are moved away; a successor does the other two. The checks ask for what only the job's wording says. The names and numbers in the job are drawn anew for each run, and Codex ran with a sandbox that reads only the system and its project. The second machine is another folder of the same Mac. One run of each, so the differences in tokens and time are not to be read closely; a step is what the agent itself counts, a turn of Claude Code or an item of Codex.

| agent | the successor gets | checks | steps | input tokens | output tokens | time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [2.1.358 (Claude Code)](results/handover-claude.json) | files and conversation (`carryon resume`) | 6 of 6 | 7 | 185k | 3,323 | 60 s |
|  | files only, same words | 0 of 6 | 10 | 203k | 2,935 | 38 s |
|  | files only, the job told again | 6 of 6 | 13 | 204k | 4,060 | 77 s |
| [codex-cli 0.179.0](results/handover-codex.json) | files and conversation (`carryon resume`) | 6 of 6 | 8 | 182k | 1,131 | 211 s |
|  | files only, same words | 0 of 6 | 14 | 223k | 718 | 74 s |
|  | files only, the job told again | 6 of 6 | 11 | 197k | 1,125 | 73 s |

<!-- /handover -->

## A pod or its node lost in the middle of a turn

<!-- kubernetes -->

`deploy/test/chaos.py` on a kind cluster on a GitHub runner (Kubernetes v1.37.0, one control plane and two workers): the service from the chart, and the pod of `deploy/agent-pod.yaml` with a stand-in for the agent that does 40 turns of 6 s. It is taken away 8 times, at random moments of a turn. [Raw data](results/kubernetes.json), one run.

| how the pod is taken | times | finished turns lost | until the successor goes on |
| --- | ---: | ---: | ---: |
| `kubectl delete pod` | 2 | 0 | 2 to 3 s |
| `kubectl delete pod --force --grace-period=0` | 2 | 0 | 2 s |
| the node's container killed (`docker kill`) | 2 | 0 | 55 to 60 s |
| the node silent, and back once another has taken over | 2 | 0 | 62 s |

In the end: all 40 steps and 300 files as written. Of the 2 silent pods that came back, the service refused each (423 Locked). A lost node takes Kubernetes about a minute to give up, which is nearly all of its row.

<!-- /kubernetes -->

## Saving and restoring, against restic and tar | zstd

<!-- bench -->

The Linux kernel tree at v6.11 with its `.git`: 85,823 files, 1847 MB. Turns: five files edited, five Python packages installed into the tree, checkout of v6.12, nothing. Measured on a GitHub runner (4 processors, 17 GB, restic 0.17.3, commit `610ab74`). Each number is the median of 3 runs, each on a runner of its own with all tools in one job; raw data of the runs: [1](results/linux-kernel-1.json), [2](results/linux-kernel-2.json), [3](results/linux-kernel-3.json).

**Client to store over the runner's own loopback:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 10.5 s, 623 MB | 10.5 s, 677 MB | 5.1 s, 592 MB |
| 5 files edited | 1.6 s, 27 kB | 2.5 s, 88 kB | 5.4 s, 593 MB |
| dependencies installed | 2.8 s, 50.6 MB | 3.8 s, 57.3 MB | 5.7 s, 638 MB |
| branch switched | 3.6 s, 81.8 MB | 4.6 s, 95.4 MB | 5.4 s, 639 MB |
| nothing changed | 1.2 s, 1 kB | 2.8 s, 13 kB | 5.4 s, 639 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 3.1 s | 1.8 s | 4.1 s |  |
| over the state before: dependencies installed | 4.2 s | 2.4 s | 5.0 s |  |
| over the state before: branch switched | 5.4 s | 5.2 s | 6.4 s |  |
| on a machine that has nothing | 7.8 s |  | 9.4 s | 7.6 s |

**The same over a link limited to 200 Mbit/s with 10 ms round trip:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 28.8 s, 627 MB | 29.6 s, 681 MB | 28.1 s, 602 MB |
| 5 files edited | 1.6 s, 27 kB | 2.8 s, 89 kB | 28.1 s, 603 MB |
| dependencies installed | 4.0 s, 50.9 MB | 4.2 s, 57.4 MB | 30.4 s, 650 MB |
| branch switched | 5.1 s, 82.2 MB | 6.5 s, 95.9 MB | 30.5 s, 651 MB |
| nothing changed | 1.3 s, 1 kB | 3.1 s, 13 kB | 30.6 s, 650 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 3.3 s | 1.9 s | 4.3 s |  |
| over the state before: dependencies installed | 6.3 s | 4.4 s | 7.5 s |  |
| over the state before: branch switched | 8.2 s | 8.1 s | 10.4 s |  |
| on a machine that has nothing | 33.5 s |  | 38.9 s | 34.0 s |

|  | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| stored after the five saves | 754 MB | 826 MB | 3096 MB |
| client's memory, save: first save | 271 MB | 305 MB | 84 MB |
| client's memory, save: 5 files edited | 85 MB | 73 MB | 84 MB |
| client's memory, save: dependencies installed | 163 MB | 186 MB | 84 MB |
| client's memory, save: branch switched | 177 MB | 193 MB | 84 MB |
| client's memory, save: nothing changed | 94 MB | 79 MB | 84 MB |
| client's memory, any restore | 315 MB | 301 MB | 118 MB |

`restic restore` changes files where they are, and so does `carryon restore --in-place`. Without it carryon builds the new tree beside the folder and swaps the two, so that a restore which is killed leaves the old tree or the new one.

`tar | zstd` uploads the whole tree every time and can only restore into an empty folder, so it has no restore over an earlier state.

<!-- /bench -->

To repeat it: run the `benchmark` workflow, or on Linux with Docker, restic and sudo, `uv run python bench/bench.py --out bench.json`, then `python bench/report.py` with the results in `bench/results/`.

## An agent's turns on eight projects

<!-- projects -->

30 first-parent commits up to the tag, replayed as 30 turns after a first save, with the project's build or install after each commit where it has one (django: byte compilation). Over 200 Mbit/s, 10 ms, on a GitHub runner (4 processors, 16 GB, restic 0.17.3, commit `7aa5e71`), one run of each. "Stored" counts the objects and, for carryon, what the service's database grew by; `tar | zstd` keeps an archive of every turn. Each name links to its raw data.

| project | tool | a turn (median) | sent in 30 | stored after | new machine |
| --- | ---: | ---: | ---: | ---: | ---: |
| [flask](results/project-flask.json) 3.1.0 | carryon | 0.30 s | 1.8 MB | 15.1 MB | 1.0 s |
| 2,568 files, 33.1 MB | restic | 0.96 s | 2.4 MB | 16.6 MB | 1.7 s |
|  | tar+zstd | 0.96 s | 348 MB | 358 MB | 0.8 s |
| [django](results/project-django.json) 5.1.4 | carryon | 0.56 s | 6.9 MB | 37.7 MB | 2.1 s |
| 7,737 files, 67.2 MB | restic | 1.44 s | 10.5 MB | 45.6 MB | 3.5 s |
|  | tar+zstd | 1.87 s | 836 MB | 857 MB | 2.0 s |
| [express](results/project-express.json) v5.0.1 | carryon | 0.37 s | 9.6 MB | 21.9 MB | 1.2 s |
| 6,738 files, 44.4 MB | restic | 1.09 s | 12.5 MB | 24.0 MB | 2.2 s |
|  | tar+zstd | 0.89 s | 298 MB | 305 MB | 0.9 s |
| [axios](results/project-axios.json) v1.7.9 | carryon | 0.79 s | 4.5 MB | 53.2 MB | 3.1 s |
| 34,715 files, 239 MB | restic | 1.62 s | 8.1 MB | 64.9 MB | 4.7 s |
|  | tar+zstd | 2.87 s | 1410 MB | 1438 MB | 2.8 s |
| [ripgrep](results/project-ripgrep.json) 14.1.1 | carryon | 0.52 s | 204 MB | 254 MB | 9.4 s |
| 1,146 files, 976 MB | restic | 1.08 s | 205 MB | 256 MB | 10.6 s |
|  | tar+zstd | 7.30 s | 3979 MB | 3954 MB | 10.4 s |
| [gin](results/project-gin.json) v1.10.0 | carryon | 0.56 s | 84.3 MB | 224 MB | 9.9 s |
| 14,539 files, 787 MB | restic | 1.25 s | 91.5 MB | 236 MB | 11.4 s |
|  | tar+zstd | 8.10 s | 5071 MB | 5105 MB | 10.6 s |
| [fmt](results/project-fmt.json) 11.1.1 | carryon | 0.33 s | 162 MB | 216 MB | 2.7 s |
| 592 files, 251 MB | restic | 0.95 s | 196 MB | 249 MB | 4.2 s |
|  | tar+zstd | 3.39 s | 1701 MB | 1731 MB | 3.2 s |
| [redis](results/project-redis.json) 7.4.1 | carryon | 0.96 s | 326 MB | 390 MB | 3.7 s |
| 2,254 files, 250 MB | restic | 1.60 s | 378 MB | 442 MB | 5.0 s |
|  | tar+zstd | 4.18 s | 2230 MB | 2264 MB | 4.0 s |

<!-- /projects -->

Where carryon does not pay:

- **A small project that is moved once** (flask, express, django, 33 to 67 MB): `tar | zstd` brings it onto a new machine as fast or faster, in one command and with no service. It loses only when the folder is saved again and again, as it then sends 10 to 28 MB a turn.
- **Time to commit:** the service now spends a moment telling a manifest as what differs from an earlier one; django's commit went from 0.07 to 0.12 s a turn (medians of one run before and one after).
- **Build folders that are rewritten whole** (ripgrep's `target`): a turn sends more than restic at the median (0.85 MB against 0.34 MB), though the same over 30 turns.

express counts one failed build: one of its commits has a `package.json` that npm cannot parse.

restic encrypts what it stores and carryon in this table does not; what encryption adds is [below](#what-the-store-holds).

To repeat it: run the `projects-benchmark` workflow, or `uv run python bench/projects.py ripgrep --out ripgrep.json`.

### What the store holds

<!-- stored -->

`bench/stored.py` on a GitHub runner: 30 commits of each project saved as 30 turns after a first save, without builds. MB of objects and of the database, after `VACUUM FULL`. Before is commit `fad119f`, which kept every manifest whole. Pruned: `carryon prune --keep-last 5`, then `carryon gc`.

| project | before | after | encrypted: before | after | encrypted, pruned to 5 | those 5 saved afresh |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [axios](results/stored-axios.json) | 8.5 | 8.0 | 8.9 | 8.5 | 7.1 | 6.5 |
| [django](results/stored-django.json) | 44.6 | 34.8 | 51.1 | 35.9 | 34.0 | 28.9 |
| [express](results/stored-express.json) | 4.0 | 3.6 | 4.5 | 4.2 | 3.1 | 2.3 |
| [flask](results/stored-flask.json) | 4.4 | 4.1 | 4.8 | 4.6 | 3.6 | 3.0 |
| [fmt](results/stored-fmt.json) | 3.0 | 2.8 | 3.2 | 3.2 | 2.2 | 2.1 |
| [gin](results/stored-gin.json) | 1.6 | 1.4 | 1.8 | 1.7 | 1.1 | 1.0 |
| [redis](results/stored-redis.json) | 16.8 | 14.6 | 18.6 | 16.1 | 14.0 | 9.8 |
| [ripgrep](results/stored-ripgrep.json) | 2.9 | 2.5 | 3.1 | 3.0 | 2.3 | 2.0 |

Pruning leaves 4 to 43 % more than saving those five turns alone would have: a pack stays while one of its chunks is needed, and nothing repacks.

<!-- /stored -->

To repeat it: run the `stored` workflow.

## Starting work: mount against a full restore

<!-- mount -->

The same kernel tree, saved once; then a machine that has nothing brings it into a folder, runs `git status` and then `tools/testing/kunit/kunit_tool_test.py`. git compares times and sizes only (`core.checkStat=minimal`, `core.trustctime=false`) in both folders. Times are counted from the start of `restore` or `mount`. A GitHub runner (4 processors, 17 GB, commit `c17a5d5`), the median of 3 runs; raw data: [1](results/mounted-1.json), [2](results/mounted-2.json), [3](results/mounted-3.json).

| from asking until | folder is there | `git status` done | test done | received |
| --- | ---: | ---: | ---: | ---: |
| loopback: restore all of it | 6.1 s | 6.2 s | 6.4 s | 622 MB |
| loopback: mount | 4.5 s | 6.1 s | 6.3 s | 62.0 MB |
| 200 Mbit/s, 10 ms: restore all of it | 28.5 s | 28.7 s | 28.8 s | 629 MB |
| 200 Mbit/s, 10 ms: mount | 4.9 s | 9.1 s | 9.4 s | 62.1 MB |

<!-- /mount -->

To repeat it: run the `mount-benchmark` workflow, or on Linux with Docker, FUSE and sudo, `uv run python bench/mounted.py --out mounted.json`.

## Many clients at once

200 clients of 20 tenants save at the same moment (120 files, 1.3 MB each), save again and restore, on a GitHub runner with 4 processors; every restored folder is compared with what was saved. Seconds, at the middle and at the 95th percentile ([raw](results/crowd.json)). Three processes run behind nginx.

| service processes | rate limit | first save | second save | restore | failed |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | none | 4.6 / 5.0 | 4.1 / 4.8 | 1.7 / 2.6 | 0 |
| 1 | 5/s | 5.3 / 8.1 | 6.2 / 9.7 | 2.5 / 5.8 | 0 |
| 3 | none | 3.3 / 3.9 | 1.8 / 2.3 | 0.6 / 0.9 | 0 |
| 3 | 5/s | 4.2 / 7.2 | 5.5 / 9.3 | 1.4 / 5.0 | 0 |
| 3, one killed | none | 3.8 / 4.6 | 2.5 / 3.0 | 2.0 / 2.6 | 0 |

With one of three killed in the middle of the first saves, 18 requests were sent again and every client finished. To repeat it: run the `crowd` workflow, or `uv run python bench/crowd.py --out crowd.json`.
