# Measurements

## Saving and restoring, against restic and tar | zstd

<!-- bench -->

The Linux kernel tree at v6.11 with its `.git`: 85,823 files, 1847 MB. Turns: five files edited, five Python packages installed into the tree, checkout of v6.12, nothing. Measured on a GitHub runner (4 processors, 17 GB, restic 0.17.3, commit `fca48aa`). Each number is the median of 3 runs, each on a runner of its own with all tools in one job; raw data of the runs: [1](results/linux-kernel-1.json), [2](results/linux-kernel-2.json), [3](results/linux-kernel-3.json).

**Client to store over the runner's own loopback:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 9.4 s, 623 MB | 9.8 s, 680 MB | 5.0 s, 593 MB |
| 5 files edited | 1.4 s, 27 kB | 2.3 s, 88 kB | 4.4 s, 593 MB |
| dependencies installed | 2.2 s, 50.7 MB | 3.1 s, 57.3 MB | 5.2 s, 639 MB |
| branch switched | 3.0 s, 81.8 MB | 3.9 s, 95.3 MB | 4.8 s, 640 MB |
| nothing changed | 1.1 s, 1 kB | 2.4 s, 13 kB | 4.7 s, 641 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 4.7 s | 2.2 s | 4.5 s |  |
| over the state before: dependencies installed | 5.6 s | 2.6 s | 5.3 s |  |
| over the state before: branch switched | 8.2 s | 5.0 s | 6.5 s |  |
| on a machine that has nothing | 7.2 s |  | 9.6 s | 8.6 s |

**The same over a link limited to 200 Mbit/s with 10 ms round trip:**

| save: time, bytes sent | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| first save | 28.3 s, 627 MB | 29.5 s, 680 MB | 27.6 s, 603 MB |
| 5 files edited | 1.5 s, 27 kB | 2.4 s, 89 kB | 27.7 s, 603 MB |
| dependencies installed | 3.6 s, 50.9 MB | 3.8 s, 57.3 MB | 29.8 s, 650 MB |
| branch switched | 5.0 s, 82.3 MB | 6.1 s, 95.8 MB | 29.9 s, 651 MB |
| nothing changed | 1.2 s, 1 kB | 2.7 s, 13 kB | 29.9 s, 651 MB |

| restore: time | carryon | carryon --in-place | restic | tar+zstd |
| --- | ---: | ---: | ---: | ---: |
| over the state before: 5 files edited | 4.4 s | 2.2 s | 4.4 s |  |
| over the state before: dependencies installed | 7.6 s | 4.7 s | 7.6 s |  |
| over the state before: branch switched | 10.7 s | 7.9 s | 9.1 s |  |
| on a machine that has nothing | 33.9 s |  | 39.1 s | 34.6 s |

|  | carryon | restic | tar+zstd |
| --- | ---: | ---: | ---: |
| stored after the five saves | 755 MB | 826 MB | 3097 MB |
| client's memory, save: first save | 270 MB | 301 MB | 84 MB |
| client's memory, save: 5 files edited | 85 MB | 73 MB | 84 MB |
| client's memory, save: dependencies installed | 166 MB | 188 MB | 83 MB |
| client's memory, save: branch switched | 176 MB | 201 MB | 83 MB |
| client's memory, save: nothing changed | 93 MB | 78 MB | 83 MB |
| client's memory, any restore | 317 MB | 309 MB | 120 MB |

`restic restore` changes files where they are, and so does `carryon restore --in-place`. Without it carryon builds the new tree beside the folder and swaps the two, so that a restore which is killed leaves the old tree or the new one.

`tar | zstd` uploads the whole tree every time and can only restore into an empty folder, so it has no restore over an earlier state.

<!-- /bench -->

To repeat it: run the `benchmark` workflow, or on Linux with Docker, restic and sudo, `uv run python bench/bench.py --out bench.json`, then `python bench/report.py` with the results in `bench/results/`.

## Starting work: mount against a full restore

<!-- mount -->

The same kernel tree, saved once; then a machine that has nothing brings it into a folder, runs `git status` and then `tools/testing/kunit/kunit_tool_test.py`. git compares times and sizes only (`core.checkStat=minimal`, `core.trustctime=false`) in both folders. Times are counted from the start of `restore` or `mount`. A GitHub runner (4 processors, 17 GB, commit `5c9bda7`), the median of 3 runs; raw data: [1](results/mounted-1.json), [2](results/mounted-2.json), [3](results/mounted-3.json).

| from asking until | folder is there | `git status` done | test done | received |
| --- | ---: | ---: | ---: | ---: |
| loopback: restore all of it | 7.3 s | 7.5 s | 7.8 s | 621 MB |
| loopback: mount | 3.7 s | 12.6 s | 12.8 s | 62.7 MB |
| 200 Mbit/s, 10 ms: restore all of it | 28.7 s | 28.8 s | 29.0 s | 629 MB |
| 200 Mbit/s, 10 ms: mount | 4.3 s | 15.6 s | 15.9 s | 63.0 MB |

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
