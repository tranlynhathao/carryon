"""Saves and restores a workspace through the steps of an agent's turns, with carryon, restic and
tar | zstd, and writes what each took to a JSON file. Linux with sudo and Docker.

The client runs in a network namespace of its own, so the bytes counted on its interface are what
it sent and received, and the same interface can be slowed down. See .github/workflows/bench.yml.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

import boto3

from carryon import chunks, packs

HOST, CLIENT = "10.200.0.1", "10.200.0.2"
S3 = f"http://{HOST}:58334"
KEYS = ("carryon-dev", "carryon-dev-secret")
LINKS = {"local": None, "200mbit": ["netem", "delay", "5ms", "rate", "200mbit", "limit", "20000"]}
DEPS = ["numpy==2.2.1", "pandas==2.2.3", "django==5.1.4", "sqlalchemy==2.0.36", "boto3==1.35.90"]
SMALL_DEPS = ["sqlalchemy==2.0.36"]
KERNEL = ("https://github.com/torvalds/linux", "v6.11", "v6.12")


KEPT = (
    "PATH,HOME,CARRYON_KEY,CARRYON_SERVER,CARRYON_WORKSPACE,RESTIC_PASSWORD,RESTIC_REPOSITORY,"
    "RESTIC_CACHE_DIR,AWS_ACCESS_KEY_ID,AWS_SECRET_ACCESS_KEY"
)


def sh(*command: str, **more: object) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, **more).stdout  # type: ignore[call-overload,no-any-return]


def inside(*command: str) -> list[str]:
    """`command` as this user, in the client's namespace."""
    enter = ["sudo", "-E", "ip", "netns", "exec", "bench"]
    become = ["sudo", "-u", os.environ["USER"], f"--preserve-env={KEPT}"]
    return [*enter, *become, "env", f"PATH={os.environ['PATH']}", *command]


def counter(name: str) -> int:
    return int(
        sh(
            "sudo",
            "ip",
            "netns",
            "exec",
            "bench",
            "cat",
            f"/sys/class/net/bench1/statistics/{name}",
        )
    )


def network() -> None:
    subprocess.run(
        "sudo ip netns del bench; sudo ip link del bench0", shell=True, capture_output=True
    )
    for line in (
        "ip netns add bench",
        "ip link add bench0 type veth peer name bench1",
        "ip link set bench1 netns bench",
        f"ip addr add {HOST}/24 dev bench0",
        "ip link set bench0 up",
        f"ip netns exec bench ip addr add {CLIENT}/24 dev bench1",
        "ip netns exec bench ip link set bench1 up",
        "ip netns exec bench ip link set lo up",
    ):
        sh("sudo", *line.split())


def shape(link: str) -> None:
    for where, device in (([], "bench0"), (["ip", "netns", "exec", "bench"], "bench1")):
        subprocess.run(
            ["sudo", *where, "tc", "qdisc", "del", "dev", device, "root"], capture_output=True
        )
        if LINKS[link]:
            sh("sudo", *where, "tc", "qdisc", "add", "dev", device, "root", *LINKS[link])


class LinkUse:
    """Megabytes that left the client's interface in each second of the block, read from the
    other end of the pair so that sampling starts no process."""

    def __enter__(self) -> LinkUse:
        self.seconds: list[float] = []
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch)
        self._thread.start()
        return self

    def _watch(self) -> None:
        arrived = Path("/sys/class/net/bench0/statistics/rx_bytes")
        last, due = int(arrived.read_text()), time.monotonic()
        while True:
            due += 1
            done = self._done.wait(max(0.0, due - time.monotonic()))
            now = int(arrived.read_text())
            self.seconds.append(round((now - last) / 1e6, 1))
            last = now
            if done:
                return

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._thread.join()


class Bench:
    def __init__(self, root: Path, smoke: bool) -> None:
        self.root, self.smoke = root, smoke
        self.ws = root / "ws"
        self.rows: list[dict[str, object]] = []
        self.s3 = boto3.client(
            "s3",
            endpoint_url=S3,
            aws_access_key_id=KEYS[0],
            aws_secret_access_key=KEYS[1],
            region_name="us-east-1",
        )

    def stored(self, bucket: str) -> int:
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket)
        return sum(o["Size"] for page in pages for o in page.get("Contents", []))

    def empty(self, bucket: str) -> None:
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            if found := [{"Key": o["Key"]} for o in page.get("Contents", [])]:
                self.s3.delete_objects(Bucket=bucket, Delete={"Objects": found, "Quiet": True})

    def measure(self, command: list[str], **row: object) -> None:
        times = self.root / "time"
        os.sync()  # or what was written just before is charged to whoever is measured next
        sent, received = counter("tx_bytes"), counter("rx_bytes")
        with LinkUse() as use:
            start = time.perf_counter()
            done = subprocess.run(
                inside("/usr/bin/time", "-f", "%M", "-o", str(times), *command),
                capture_output=True,
                text=True,
            )
            seconds = time.perf_counter() - start
        if done.returncode:
            sys.exit(f"{command} failed: {done.stderr[-2000:]}")
        row |= {
            "seconds": round(seconds, 2),
            "peak_rss_mb": round(int(times.read_text().split()[-1]) / 1024),
            "sent": counter("tx_bytes") - sent,
            "received": counter("rx_bytes") - received,
        }
        if row["op"] == "save":
            row["sent_each_second"] = use.seconds
        if done.stdout.startswith("{"):  # carryon says where its time went
            said = json.loads(done.stdout)
            row["phases"] = {name: round(took, 2) for name, took in said["seconds"].items()}
            if "requests" in said:
                row["requests"] = said["requests"]
        print(json.dumps(row), flush=True)
        self.rows.append(row)

    # The workload

    def make(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)
        if not (source := self.root / "source").exists():
            if self.smoke:
                self._toy(source)
            else:
                url, old, new = KERNEL
                sh("git", "clone", "-q", "--depth", "1", "--branch", old, url, str(source))
                sh("git", "-C", str(source), "fetch", "-q", "--depth", "1", "origin", "tag", new)
        sh("cp", "-a", str(source), str(self.ws))
        # Or git would take every copied file for changed, and the switch would rewrite them all.
        sh("git", "-C", str(self.ws), "update-index", "-q", "--refresh")

    def _toy(self, source: Path) -> None:
        def git(*args: str) -> None:
            sh(
                "git",
                "-C",
                str(source),
                "-c",
                "user.name=bench",
                "-c",
                "user.email=bench@localhost",
                "-c",
                "commit.gpgsign=false",
                *args,
            )

        choose = random.Random(1)
        source.mkdir(parents=True)
        for i in range(2000):
            path = source / f"d{i % 40}" / f"f{i}.c"
            path.parent.mkdir(exist_ok=True)
            path.write_text(
                "".join(
                    f"int v{choose.randrange(10**9)};\n" for _ in range(choose.randrange(1, 200))
                )
            )
        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "one")
        git("tag", "v6.11")
        for path in sorted(source.glob("d1*/*.c")):
            path.write_text(path.read_text() + "int more;\n")
        git("commit", "-qam", "two")
        git("tag", "v6.12")
        git("checkout", "-q", "v6.11")

    def step(self, name: str) -> None:
        if name == "edit":
            files = sorted(p for p in self.ws.rglob("*.c") if ".git" not in p.parts)
            for path in random.Random(2).sample(files, 5):
                with path.open("a") as file:
                    file.write("/* one more line */\n")
        elif name == "install":
            sh(
                "uv",
                "pip",
                "install",
                "-q",
                "--python",
                sys.executable,
                "--target",
                str(self.ws / ".deps"),
                *(SMALL_DEPS if self.smoke else DEPS),
            )
        elif name == "switch":
            sh("git", "-C", str(self.ws), "checkout", "-q", "-f", "v6.12")

    # The tools: how each saves the workspace and brings it into a folder

    def save(self, tool: str, link: str, turn: int) -> list[str]:
        if tool == "carryon":
            return ["carryon", "save", str(self.ws), "--workspace", link, "--json"]
        if tool == "restic":
            return ["restic", "backup", "-q", "--exclude", ".carryon", str(self.ws)]
        archive = self.root / "out.tar.zst"
        pack = f"tar -C {self.ws} --exclude=.carryon -cf - . | zstd -q -3 -T0 -f -o {archive}"
        put = f"{sys.executable} {__file__} --root {self.root} --put {link}-{turn}"
        return ["sh", "-c", f"{pack} && {put}"]

    def restore(self, tool: str, link: str, turn: int, into: Path) -> list[str]:
        if tool == "carryon":
            about = ["--workspace", link, "--overwrite", "--json"]
            return ["carryon", "restore", "@-1", str(into), *about]
        if tool == "restic":
            return [
                "restic",
                "restore",
                "-q",
                f"latest:{self.ws}",
                "--target",
                str(into),
                "--overwrite",
                "if-changed",
                "--delete",
            ]
        get = f"{sys.executable} {__file__} --root {self.root} --get {link}-{turn}"
        unpack = f"zstd -q -dc {self.root}/in.tar.zst | tar -C {into} -xpf -"
        return ["sh", "-c", f"{get} && mkdir -p {into} && {unpack}"]

    def run(self, link: str) -> None:
        self.make()
        shape(link)
        buckets = {"carryon": "carryon", "restic": f"restic-{link}", "tar+zstd": "tar"}
        for bucket in buckets.values():
            if bucket not in [b["Name"] for b in self.s3.list_buckets()["Buckets"]]:
                self.s3.create_bucket(Bucket=bucket)
        os.environ["RESTIC_REPOSITORY"] = f"s3:{S3}/restic-{link}"
        sh(*inside("restic", "init", "-q"))
        steps = ["first", "edit", "install", "switch", "unchanged"]
        for turn, step in enumerate(steps):
            self.step(step)
            files, size = census(self.ws)
            for tool, bucket in buckets.items():
                before = self.stored(bucket)
                about = {"link": link, "tool": tool, "step": step, "files": files, "bytes": size}
                self.measure(self.save(tool, link, turn), op="save", **about)
                self.rows[-1]["stored"] = self.stored(bucket) - before
                # Over the folder that holds the state of the step before (tar starts anew).
                warm = self.root / f"warm-{tool}"
                if tool == "tar+zstd":
                    shutil.rmtree(warm, ignore_errors=True)
                if tool != "tar+zstd" or step in ("first", "unchanged"):
                    self.measure(
                        self.restore(tool, link, turn, warm),
                        op="fresh restore" if tool == "tar+zstd" else "restore",
                        **about,
                    )
                    same(self.ws, warm)
                # restic changes files where they are; carryon does that only when asked to.
                if tool == "carryon":
                    where = self.root / "warm-in-place"
                    into = [*self.restore(tool, link, turn, where), "--in-place"]
                    self.measure(into, op="restore", **about | {"tool": "carryon --in-place"})
                    same(self.ws, where)
                if step == "unchanged" and tool != "tar+zstd":  # a machine that has nothing
                    cold = self.root / f"cold-{tool}"
                    self.measure(self.restore(tool, link, turn, cold), op="fresh restore", **about)
                    same(self.ws, cold)
                    shutil.rmtree(cold)
        for tool in buckets:
            shutil.rmtree(self.root / f"warm-{tool}", ignore_errors=True)
        shutil.rmtree(self.root / "warm-in-place", ignore_errors=True)
        for bucket in buckets.values():  # a runner's disk does not hold two links' worth
            self.empty(bucket)


def walk(root: Path) -> dict[str, tuple[object, ...]]:
    out: dict[str, tuple[object, ...]] = {}
    for folder, folders, files in os.walk(root):
        folders[:] = [d for d in folders if d != ".carryon"]
        for name in folders + files:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                what: object = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                with open(path, "rb") as file:
                    what = hashlib.file_digest(file, "sha256").hexdigest()
            else:
                what = ""
            out[os.path.relpath(path, root)] = (
                stat.S_IFMT(info.st_mode),
                stat.S_IMODE(info.st_mode) & 0o777,
                what,
            )
    return out


def census(root: Path) -> tuple[int, int]:
    sizes = [
        os.lstat(os.path.join(f, n)).st_size
        for f, d, names in os.walk(root)
        if ".carryon" not in f
        for n in names
    ]
    return len(sizes), sum(sizes)


def same(one: Path, other: Path) -> None:
    a, b = walk(one), walk(other)
    if a != b:
        wrong = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
        sys.exit(f"{other} differs from {one} in {len(wrong)} paths, such as {wrong[:5]}")


def transfer(name: str, root: Path, *, put: bool) -> None:
    s3 = boto3.client(
        "s3",
        endpoint_url=S3,
        aws_access_key_id=KEYS[0],
        aws_secret_access_key=KEYS[1],
        region_name="us-east-1",
    )
    if put:
        s3.upload_file(str(root / "out.tar.zst"), "tar", name)
    else:
        s3.download_file("tar", name, str(root / "in.tar.zst"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/tmp/bench"))
    parser.add_argument("--out", type=Path, default=Path("bench.json"))
    parser.add_argument("--smoke", action="store_true", help="a small made-up tree")
    parser.add_argument("--links", nargs="+", default=list(LINKS), choices=list(LINKS))
    parser.add_argument("--put", help=argparse.SUPPRESS)
    parser.add_argument("--get", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.put or args.get:
        return transfer(args.put or args.get, args.root, put=bool(args.put))

    args.root.mkdir(parents=True, exist_ok=True)
    os.environ |= {
        "CARRYON_KEY": "bench",
        "CARRYON_SERVER": f"http://{HOST}:58090",
        "RESTIC_PASSWORD": "bench",
        "RESTIC_CACHE_DIR": str(args.root / "restic-cache"),
        "AWS_ACCESS_KEY_ID": KEYS[0],
        "AWS_SECRET_ACCESS_KEY": KEYS[1],
    }
    network()
    sh("docker", "compose", "-f", "compose.yaml", "-f", "bench/compose.yaml", "up", "-d", "--wait")
    service = os.environ | {
        "DATABASE_URL": "postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon",
        "S3_ENDPOINT": "http://127.0.0.1:58334",
        "S3_PUBLIC_ENDPOINT": S3,
        "S3_ACCESS_KEY": KEYS[0],
        "S3_SECRET_KEY": KEYS[1],
        "CARRYON_BOOTSTRAP_KEY": "bench",
    }
    bench = Bench(args.root, args.smoke)
    for link in args.links:
        # A tenant of its own, so that nothing is stored already.
        key = service["CARRYON_BOOTSTRAP_KEY"] = os.environ["CARRYON_KEY"] = f"bench-{link}"
        with (args.root / f"server-{key}.log").open("w") as log:
            server = subprocess.Popen(
                ["carryon", "serve", "--host", HOST, "--port", "58090"],
                env=service,
                stdout=log,
                stderr=log,
            )
            try:
                wait_for(f"http://{HOST}:58090/healthz")
                bench.run(link)
            finally:
                server.terminate()
                server.wait()
        found = {"machine": machine(), "rates": rates(), "smoke": args.smoke, "rows": bench.rows}
        args.out.write_text(json.dumps(found, indent=1))


def wait_for(url: str) -> None:
    for _ in range(100):
        try:
            urllib.request.urlopen(url)
            return
        except OSError:
            time.sleep(0.2)
    sys.exit(f"{url} did not answer")


def rates() -> dict[str, int]:
    """MB/s of one thread for each thing a first save does to the contents of a large file."""
    data = random.Random(3).randbytes(64 << 20)
    half, mega = 512 << 10, 1 << 20
    work: dict[str, Callable[[], object]] = {
        "cut, python": lambda: chunks.cut_python(data),
        "cut, rust": lambda: chunks.cut(data),
        "blake3": lambda: [chunks.digest(data[i : i + half]) for i in range(0, len(data), half)],
        "zstd -3": lambda: [packs.compress(data[i : i + mega]) for i in range(0, len(data), mega)],
    }
    found = {}
    for name, one in work.items():
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            one()
            best = min(best, time.perf_counter() - start)
        found[name] = round(len(data) / best / 1e6)
    return found


def machine() -> dict[str, object]:
    memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return {
        "system": platform.platform(),
        "processors": os.cpu_count(),
        "memory_gb": round(memory / 1e9),
        "python": platform.python_version(),
        "restic": sh("restic", "version").split()[1],
        "zstd": sh("zstd", "--version").strip(),
        "commit": sh("git", "rev-parse", "HEAD").strip(),
    }


if __name__ == "__main__":
    main()
