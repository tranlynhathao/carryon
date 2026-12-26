"""Where the bytes of a store go: the commits of a project saved as turns, and then what the
objects and the database hold, by kind. No build and no other tool: for finding what to make
smaller. Needs a running service (CARRYON_SERVER, CARRYON_KEY) and, to read what it stores,
DATABASE_URL and the S3_* variables it was started with, all of them fresh for each run.

    python bench/stored.py https://github.com/django/django 5.1.4 [--sealed] [--keep 5]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import boto3
import psycopg

from carryon.client import HttpRemote
from carryon.remote import Remote
from carryon.save import save
from carryon.sealed import Sealed


def git(folder: Path, *arguments: str) -> str:
    command = ["git", "-C", str(folder), *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def objects() -> dict[str, int]:
    """Bytes of the manifests and of the packs in the store."""
    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["S3_ENDPOINT"],
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name="us-east-1",
    )
    found = {"manifests": 0, "packs": 0}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket="carryon"):
        for one in page.get("Contents", []):
            found["manifests" if "/manifests/" in one["Key"] else "packs"] += one["Size"]
    return found


def database() -> int:
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as db:
        db.execute("VACUUM FULL")  # what the rows take, not what the files have grown to
        row = db.execute("SELECT pg_database_size(current_database())").fetchone()
    assert row
    return int(row[0])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("repository")
    parser.add_argument("tag")
    parser.add_argument("--turns", type=int, default=30)
    parser.add_argument("--sealed", action="store_true", help="encrypt with a key of its own")
    parser.add_argument("--keep", type=int, help="then prune to this many turns and collect")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch) / "work"
        depth = "200"
        clone = ["git", "clone", "-q", "--depth", depth, "--branch", args.tag]
        subprocess.run([*clone, args.repository, str(work)], check=True)
        commits = git(work, "rev-list", "--first-parent", "-n", str(args.turns + 1), "HEAD")
        before, rows = objects(), database()
        service = HttpRemote(
            os.environ["CARRYON_SERVER"], os.environ["CARRYON_KEY"], uuid.uuid4().hex
        )
        remote: Remote = Sealed(service, os.urandom(32)) if args.sealed else service
        sent = 0
        for commit in commits.split()[::-1]:
            git(work, "checkout", "-q", "-f", commit)
            sent += save(work, remote).sent

        def held() -> dict[str, int]:
            now = objects()
            return {
                "packs": now["packs"] - before["packs"],
                "manifests": now["manifests"] - before["manifests"],
                "database": database() - rows,
            }

        record = {
            "repository": args.repository,
            "tag": args.tag,
            "turns": args.turns,
            "sealed": args.sealed,
            "sent": sent,
            "held": held(),
        }
        if args.keep:
            from carryon.retention import prune

            prune(service, remote, args.keep)
            gc = ["carryon", "gc", "--older-than", "0"]
            asked = subprocess.run([*gc, "--help"], check=True, capture_output=True, text=True)
            if "--keep-moved" in asked.stdout:  # an earlier carryon removes what it moved at once
                gc += ["--keep-moved", "0"]
            start = time.perf_counter()
            subprocess.run(gc, check=True, stdout=sys.stderr)
            record["gc_seconds"] = round(time.perf_counter() - start, 1)
            record |= {"keep": args.keep, "held_after_prune": held()}
        print(json.dumps(record))


if __name__ == "__main__":
    main()
