"""The command line."""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .client import HttpRemote, ServiceError
from .index import UnsafeStateError
from .packs import CorruptError
from .remote import Remote
from .restore import NotEmptyError, SwapError, restore
from .save import WorkspaceChangedError, save
from .tree import MOST_BYTES, TooLargeError, UnsafeManifestError

if TYPE_CHECKING:
    from .server import Settings

FAILURES = (
    TooLargeError,
    UnsafeStateError,
    SwapError,
    ServiceError,
    CorruptError,
    NotEmptyError,
    WorkspaceChangedError,
    UnsafeManifestError,
)


def main() -> None:
    args = _parser().parse_args()
    try:
        args.run(args)
    except httpx.TransportError as e:
        sys.exit(f"carryon: cannot reach {e.request.url.host}:{e.request.url.port}: {e}")
    except FAILURES as e:
        sys.exit(f"carryon: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


def _service(args: argparse.Namespace) -> HttpRemote:
    key = os.environ.get("CARRYON_KEY")
    if not key:
        sys.exit("carryon: set CARRYON_KEY to your API key")
    return HttpRemote(args.server, key, args.workspace)


def _remote(args: argparse.Namespace) -> Remote:
    """The service, behind encryption if CARRYON_SECRET holds a secret."""
    service = _service(args)
    secret = os.environ.get("CARRYON_SECRET")
    if not secret:
        return service
    try:
        from .sealed import Sealed

        return Sealed(service, bytes.fromhex(secret))
    except ImportError:
        sys.exit("carryon: encryption needs the 'crypto' extra")
    except ValueError:
        sys.exit("carryon: CARRYON_SECRET must be 64 hex digits, as `carryon keygen` prints")


def _keygen(args: argparse.Namespace) -> None:
    print(secrets.token_hex(32))


def _save(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    done = save(args.folder, _remote(args), ignore=frozenset(os.fsencode(n) for n in args.ignore))
    print(done.snapshot)
    _note(f"{done.files} files, {done.read} read, {_size(done.sent)} sent", start)


def _restore(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    done = restore(
        args.folder,
        _remote(args),
        args.snapshot,
        overwrite=args.overwrite,
        in_place=args.in_place,
        max_bytes=args.max_bytes,
    )
    _note(f"{done.files} files, {done.written} written, {_size(done.fetched)} fetched", start)


def _log(args: argparse.Namespace) -> None:
    for s in _service(args).snapshots():
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.created_at))
        print(f"{s.id}  {when}  {s.files:>7} files  {_size(s.bytes):>9}")


def _delete(args: argparse.Namespace) -> None:
    _service(args).delete(args.snapshot)


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .server import create_app

    app = create_app(_settings(), bootstrap_key=os.environ.get("CARRYON_BOOTSTRAP_KEY", ""))
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


def _collect(args: argparse.Namespace) -> None:
    from psycopg_pool import ConnectionPool

    from .catalog import Catalog
    from .server import Store, collect_garbage

    settings = _settings()
    with ConnectionPool(settings.database, min_size=1) as pool:
        count = collect_garbage(Catalog(pool), Store(settings), timedelta(hours=args.older_than))
    print(f"{count} objects removed")


def _settings() -> Settings:
    from .server import Settings  # the client works without the server's packages

    def read(name: str, default: str | None = None) -> str:
        value = os.environ.get(name, default)
        if value is None:
            sys.exit(f"carryon: set {name}")
        return value

    return Settings(
        database=read("DATABASE_URL"),
        s3_endpoint=read("S3_ENDPOINT"),
        s3_access_key=read("S3_ACCESS_KEY"),
        s3_secret_key=read("S3_SECRET_KEY"),
        bucket=read("S3_BUCKET", "carryon"),
        s3_public_endpoint=read("S3_PUBLIC_ENDPOINT", ""),
    )


def _note(text: str, start: float) -> None:
    print(f"{text}, {time.perf_counter() - start:.2f} s", file=sys.stderr)


def _size(count: float) -> str:
    for unit in ("B", "kB", "MB"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.1f} GB"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="carryon", description=__doc__)
    env = os.environ
    client = argparse.ArgumentParser(add_help=False)
    client.add_argument("--server", default=env.get("CARRYON_SERVER", "http://localhost:58090"))
    client.add_argument("--workspace", default=env.get("CARRYON_WORKSPACE", "default"))
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(name: str, run: object, help: str, **more: object) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=help, description=help, **more)  # type: ignore[arg-type]
        added.set_defaults(run=run)
        return added

    c = command("save", _save, "Save a folder and print the snapshot's id", parents=[client])
    c.add_argument("folder", type=Path, nargs="?", default=Path())
    c.add_argument("--ignore", action="append", default=[], metavar="NAME", help="repeatable")
    c = command("restore", _restore, "Make a folder equal to a snapshot", parents=[client])
    c.add_argument("snapshot")
    c.add_argument("folder", type=Path)
    c.add_argument(
        "--overwrite", action="store_true", help="change and delete what the folder holds"
    )
    c.add_argument(
        "--in-place", action="store_true", help="change files where they are, for a mount point"
    )
    c.add_argument(
        "--max-bytes", type=int, default=MOST_BYTES, help="refuse a snapshot that holds more"
    )
    command("log", _log, "List a workspace's snapshots", parents=[client])
    c = command("rm", _delete, "Delete a snapshot", parents=[client])
    c.add_argument("snapshot")
    command("keygen", _keygen, "Print a new secret for CARRYON_SECRET")
    c = command("serve", _serve, "Run the service")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8080)
    c = command("gc", _collect, "Remove stored data that no snapshot needs")
    c.add_argument("--older-than", type=float, default=24, metavar="HOURS")
    return parser
