"""The command line."""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import secrets
import shlex
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import msgspec

from .agent import Folder, after_turn, serve_mcp, workspace_of
from .client import HttpRemote, ServiceError
from .index import UnsafeStateError
from .packs import CorruptError
from .remote import Remote
from .restore import NotEmptyError, SwapError, restore
from .save import WorkspaceChangedError, save
from .tree import MOST_BYTES, TooLargeError, UnsafeManifestError
from .workspace import diff, fork, turn_id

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


def _keep_memory_small() -> None:
    """glibc keeps freed buffers, in a pool per thread: a client that passes packs from thread to
    thread grows to several times what it uses."""
    if sys.platform == "linux" and hasattr(libc := ctypes.CDLL(None), "mallopt"):
        libc.mallopt(-3, 1 << 20)  # M_MMAP_THRESHOLD: a large buffer is returned once freed
        libc.mallopt(-8, 2)  # M_ARENA_MAX


def main() -> None:
    args = _parser().parse_args()
    _keep_memory_small()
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
    remote = HttpRemote(args.server, key, args.workspace)
    if held := os.environ.get("CARRYON_FENCE_FILE"):  # written by `carryon sidecar` in a pod
        from .pod import read_token

        remote.fence = read_token(Path(held))
    return remote


def _remote(args: argparse.Namespace) -> Remote:
    """The service, behind encryption if CARRYON_SECRET holds a secret."""
    service = _service(args)
    secret = os.environ.get("CARRYON_SECRET")
    if not secret:
        return service
    try:
        from .sealed import Sealed

        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        return Sealed(service, bytes.fromhex(secret), state / "carryon" / "heads", args.server)
    except ImportError:
        sys.exit("carryon: encryption needs the 'crypto' extra")
    except ValueError:
        sys.exit("carryon: CARRYON_SECRET must be 64 hex digits, as `carryon keygen` prints")


def _keygen(args: argparse.Namespace) -> None:
    print(secrets.token_hex(32))


def _limit(text: str) -> str:
    if text != "default" and not (text.isdecimal() and int(text) < 1 << 62):
        raise argparse.ArgumentTypeError("a number of bytes, or 'default'")
    return text


def _positive(text: str) -> int:
    if not text.isdecimal() or not int(text):
        raise argparse.ArgumentTypeError("a number from 1 up")
    return int(text)


def _ignored(args: argparse.Namespace) -> frozenset[bytes]:
    return frozenset(os.fsencode(n) for n in args.ignore)


def _turn(remote: Remote, ref: str) -> str:
    try:
        return turn_id(remote, ref)
    except LookupError as e:
        sys.exit(f"carryon: {e}")


def _save(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    done = save(args.folder, _remote(args), ignore=_ignored(args), note=args.note)
    print(msgspec.json.encode(done).decode() if args.json else done.snapshot)
    _note(f"{done.files} files, {done.read} read, {_size(done.sent)} sent", start)


def _restore(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    remote = _remote(args)
    done = restore(
        args.folder,
        remote,
        _turn(remote, args.snapshot),
        overwrite=args.overwrite,
        in_place=args.in_place,
        ignore=_ignored(args),
        max_bytes=args.max_bytes,
    )
    if args.json:
        print(msgspec.json.encode(done).decode())
    _note(f"{done.files} files, {done.written} written, {_size(done.fetched)} fetched", start)


def _folder(args: argparse.Namespace, folder: Path) -> Folder:
    def connect(workspace: str) -> Remote:
        return _remote(argparse.Namespace(server=args.server, workspace=workspace))

    name = args.workspace_given or workspace_of(folder)
    return Folder(folder, connect, name, _ignored(args))


def _mcp(args: argparse.Namespace) -> None:
    try:
        serve_mcp(_folder(args, args.folder))
    except ImportError:
        sys.exit("carryon: the MCP server needs the 'mcp' extra")


def _hook(args: argparse.Namespace) -> None:
    """Never exits with 2, which would make the agent go on with its turn."""
    payload = sys.stdin.read()
    folder, note = after_turn(payload)
    known = _folder(args, folder)
    snapshot, words = known.saved(note)
    print(words, file=sys.stderr)
    if args.conversation:
        _keep_conversation(args, payload, known, snapshot, "" if note == "turn" else note)


def _keep_conversation(
    args: argparse.Namespace, payload: str, known: Folder, snapshot: str, message: str
) -> None:
    """After the files, so that they are saved whatever becomes of the conversation."""
    if not os.environ.get("CARRYON_SECRET"):
        sys.exit("carryon: the conversation is not saved: it needs CARRYON_SECRET")
    try:
        from . import conversation
    except ImportError:
        sys.exit("carryon: encryption needs the 'crypto' extra")
    name = args.workspace_given or workspace_of(known.folder)
    remote = _remote(
        argparse.Namespace(server=args.server, workspace=conversation.workspace_for(name))
    )
    try:
        talk, path = conversation.current(payload, known.folder)
        data = conversation.settled(path, message)
        conversation.keep(talk, data, snapshot, remote)
    except (conversation.ConversationError, OSError) as e:
        sys.exit(f"carryon: the conversation is not saved: {e}")
    print(f"with the conversation: {_size(len(data))}", file=sys.stderr)


def _resume(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    folder = args.folder.resolve()
    name = args.workspace_given or workspace_of(folder)

    def connect(workspace: str) -> Remote:
        return _remote(argparse.Namespace(server=args.server, workspace=workspace))

    if args.holder:
        _take(args, name)
    remote = connect(name)
    turns = remote.snapshots()
    if not turns:
        if not args.or_new:
            sys.exit(f"carryon: nothing is saved in the workspace {name!r}: see --workspace")
        folder.mkdir(parents=True, exist_ok=True)
        print(f"nothing is saved in {name!r} yet: {folder} starts empty", file=sys.stderr)
        return
    if args.holder:
        from .pod import is_empty

        if not is_empty(folder):  # this pod was here before: what it holds is the newer
            print(f"{folder} holds files already, and keeps them", file=sys.stderr)
            return
    done = restore(
        folder,
        remote,
        turns[0].id,
        overwrite=args.overwrite or bool(args.holder),
        in_place=os.path.ismount(folder),
        ignore=_ignored(args),
    )
    _note(f"{done.files} files, {done.written} written, {_size(done.fetched)} fetched", start)
    if not os.environ.get("CARRYON_SECRET"):
        print("no conversation: it is only saved with CARRYON_SECRET", file=sys.stderr)
        return

    from . import conversation

    try:
        found = conversation.latest(connect(conversation.workspace_for(name)))
        if not found:
            print("no conversation was saved: see `carryon hook --conversation`", file=sys.stderr)
            return
        talk, data = found
        back = conversation.put_back(talk, data, folder)
    except (conversation.ConversationError, OSError) as e:
        sys.exit(f"carryon: the files are restored, the conversation is not: {e}")
    kept = " (what is here goes further, and stays)" if back.kept_local else ""
    print(f"the conversation is at {back.transcript}{kept}", file=sys.stderr)
    if talk.turn != turns[0].id:
        print("the files are from after the conversation's last saved turn", file=sys.stderr)
    if talk.folder != str(folder):
        print(f"the agent worked in {talk.folder}; it is {folder} now", file=sys.stderr)
    print(f"cd {shlex.quote(str(folder))} && {shlex.join(back.command)}")


def _take(args: argparse.Namespace, workspace: str) -> None:
    """Hold the workspace before anything of it is read, so that no one writes to it after."""
    from . import pod

    if not args.fence_file:
        sys.exit("carryon: --holder needs --fence-file")
    _log_to_stderr()
    service = _service(argparse.Namespace(server=args.server, workspace=workspace))
    pod.write_token(args.fence_file, pod.take(service, args.holder, args.lease_seconds))
    os.environ["CARRYON_FENCE_FILE"] = str(args.fence_file)


def _sidecar(args: argparse.Namespace) -> None:
    from . import pod

    _log_to_stderr()
    folder = args.folder.resolve()
    args.workspace_given = args.workspace_given or workspace_of(folder)
    os.environ["CARRYON_FENCE_FILE"] = str(args.fence_file)  # for every commit below
    service = _service(argparse.Namespace(server=args.server, workspace=args.workspace_given))

    def save(payload: str) -> None:
        known = _folder(args, folder)
        _, note = after_turn(payload)
        snapshot, words = known.saved(note)
        print(words, file=sys.stderr)
        if args.conversation and payload:
            try:
                _keep_conversation(args, payload, known, snapshot, "" if note == "turn" else note)
            except SystemExit as e:  # said why; the files are saved, the next turn tries again
                print(e, file=sys.stderr)

    sys.exit(
        pod.sidecar(service, args.holder, args.lease_seconds, args.fence_file, args.turns, save)
    )


def _mount(args: argparse.Namespace) -> None:
    try:
        from .mount import mount
    except (ImportError, OSError):  # OSError: libfuse is not there
        sys.exit("carryon: mount needs Linux and carryon's Rust extension (the 'native' extra)")
    start = time.perf_counter()
    remote = _remote(args)

    def ready(files: int, size: int) -> None:
        _note(f"{files} files, {_size(size)} at {args.folder}", start)

    try:
        mount(
            args.folder,
            remote,
            _turn(remote, args.snapshot),
            cache=args.cache,
            fill=not args.no_fill,
            ready=ready,
        )
    except (OSError, ValueError) as e:  # the folder or the cache will not do
        sys.exit(f"carryon: {e}")


def _log(args: argparse.Namespace) -> None:
    snapshots = _remote(args).snapshots()[::-1]
    turns = {s.id: f"@{n}" for n, s in enumerate(snapshots, 1)}
    for s in snapshots:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s.created_at))
        # The store cannot count the files of an encrypted snapshot.
        holds = (
            "" if os.environ.get("CARRYON_SECRET") else f"{s.files:>7} files {_size(s.bytes):>9}"
        )
        parent = turns.get(s.parent, s.parent[:8])
        after = f"after {parent}" if parent else ""
        note = f"{s.note} (pinned)" if s.pinned else s.note
        print(f"{turns[s.id]:>5}  {s.id}  {when}  {holds}  {after:<10}  {note}".rstrip())


def _diff(args: argparse.Namespace) -> None:
    remote = _remote(args)
    for what, path in diff(remote, _turn(remote, args.old), _turn(remote, args.new)):
        print(f"{what[0].upper() if what != 'changed' else 'M'}  {os.fsdecode(path)}")


def _fork(args: argparse.Namespace) -> None:
    source = _remote(args)
    snapshot = _turn(source, args.snapshot)
    for name in args.into:
        into = _remote(argparse.Namespace(server=args.server, workspace=name))
        print(f"{name}  {fork(source, snapshot, into)}")


def _delete(args: argparse.Namespace) -> None:
    service, remote = _service(args), _remote(args)
    snapshot = _turn(remote, args.snapshot)
    service.delete(snapshot)
    if remote is not service:
        from .sealed import Sealed

        assert isinstance(remote, Sealed)
        remote.forget(snapshot)


def _prune(args: argparse.Namespace) -> None:
    from . import conversation
    from .retention import prune

    total = 0
    # A folder's conversations are kept by the same rule as its files.
    for name in (args.workspace, conversation.workspace_for(args.workspace)):
        of = argparse.Namespace(server=args.server, workspace=name)
        if name != args.workspace and not os.environ.get("CARRYON_SECRET"):
            continue  # there are conversations only with a secret
        gone = prune(
            _service(of), _remote(of), args.keep_last, args.keep_daily, dry_run=args.dry_run
        )
        total += len(gone)
        for snapshot in gone:
            print(f"{'would remove' if args.dry_run else 'removed'} {snapshot} of {name}")
    if total and not args.dry_run:
        print("`carryon gc`, on the service, frees what nothing needs any more", file=sys.stderr)


def _pin(args: argparse.Namespace) -> None:
    service, remote = _service(args), _remote(args)
    service.pin(_turn(remote, args.snapshot), not args.undo)


def _log_to_stderr() -> None:
    shown = logging.StreamHandler()
    shown.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger("carryon").addHandler(shown)
    logging.getLogger("carryon").setLevel(logging.INFO)


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .server import create_app

    _log_to_stderr()
    app = create_app(_settings(), bootstrap_key=os.environ.get("CARRYON_BOOTSTRAP_KEY", ""))
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


def _collect(args: argparse.Namespace) -> None:
    from psycopg_pool import ConnectionPool

    from .catalog import Catalog
    from .repack import repack
    from .server import Store, collect_garbage

    settings = _settings()
    older = timedelta(hours=args.older_than)
    with ConnectionPool(settings.database, min_size=1) as pool:
        catalog, store = Catalog(pool), Store(settings)
        count = collect_garbage(catalog, store, older)
        if args.repack_below > 0:
            keep = timedelta(hours=args.keep_moved)
            done = repack(catalog, store, older, keep, args.repack_below / 100)
            print(
                f"{done.packs} packs written again as {done.into},"
                f" {done.before - done.after} bytes fewer; {done.left} left for another time"
            )
            count += collect_garbage(catalog, store, older)
    print(f"{count} objects removed")


def _check(args: argparse.Namespace) -> None:
    from psycopg_pool import ConnectionPool

    from .catalog import Catalog
    from .check import check
    from .server import Store

    settings = _settings()
    with ConnectionPool(settings.database, min_size=1) as pool:
        found = check(Catalog(pool), Store(settings), data=args.data)
    for problem in found.damaged:
        print(f"damaged: {problem}")
    read = f", {found.verified} chunks read and hashed" if args.data else ""
    print(f"{found.snapshots} snapshots, {found.packs} packs of {_size(found.bytes)}{read}")
    print(
        f"not needed: {found.unneeded} packs of {_size(found.unneeded_bytes)},"
        f" {found.waiting} objects waiting to be removed,"
        f" {found.orphans} objects of {_size(found.orphan_bytes)} that nothing refers to"
    )
    if found.damaged:
        sys.exit(f"carryon: {len(found.damaged)} things are damaged")


def _quota(args: argparse.Namespace) -> None:
    from psycopg_pool import ConnectionPool

    from .catalog import Catalog

    key = os.environ.get("CARRYON_KEY")
    if not key:
        sys.exit("carryon: set CARRYON_KEY to the API key of the tenant")
    settings = _settings()
    with ConnectionPool(settings.database, min_size=1) as pool:
        catalog = Catalog(pool, quota=settings.quota_bytes)
        catalog.migrate()
        if args.bytes is not None:
            catalog.add_tenant(key)
        tenant = catalog.tenant(key)
        if tenant is None:
            sys.exit("carryon: no tenant has this key")
        if args.bytes is not None:
            catalog.set_quota(tenant, None if args.bytes == "default" else int(args.bytes))
        used, quota = catalog.usage(tenant)
    print(f"{_size(used)} of {_size(quota) if quota else 'no limit'}")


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
        quota_bytes=int(read("CARRYON_QUOTA_BYTES", "0")),
        rate=float(read("CARRYON_RATE", "0")),
        burst=int(read("CARRYON_BURST", "0")),
        metrics_key=read("CARRYON_METRICS_KEY", ""),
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
    c.add_argument("--json", action="store_true", help="print what was done, with its times")
    c.add_argument("--note", default="", help="what happened in this turn")
    agent = argparse.ArgumentParser(add_help=False)
    agent.add_argument("--server", default=env.get("CARRYON_SERVER", "http://localhost:58090"))
    agent.add_argument("--workspace", dest="workspace_given", help="by default, the folder's name")
    agent.add_argument("--ignore", action="append", default=[], metavar="NAME", help="repeatable")
    c = command("mcp", _mcp, "Offer a folder's turns to an agent over MCP", parents=[agent])
    c.add_argument("folder", type=Path, nargs="?", default=Path())
    c = command(
        "hook", _hook, "Save after a turn, as a Stop hook of Claude Code or Codex", parents=[agent]
    )
    c.add_argument(
        "--conversation",
        action="store_true",
        help="also save this session's transcript, sealed: needs CARRYON_SECRET",
    )
    c = command(
        "resume",
        _resume,
        "Restore a folder's newest turn and the agent's conversation with it",
        parents=[agent],
    )
    c.add_argument("folder", type=Path, nargs="?", default=Path())
    c.add_argument(
        "--overwrite", action="store_true", help="change and delete what the folder holds"
    )
    c.add_argument(
        "--or-new", action="store_true", help="start empty if nothing is saved yet, not fail"
    )
    c.add_argument(
        "--holder", help="take the workspace first, under this name, as a pod's first container"
    )
    c.add_argument("--fence-file", type=Path, help="where the lease's token is noted")
    c.add_argument("--lease-seconds", type=int, default=30)
    c = command(
        "sidecar",
        _sidecar,
        "Save a pod's workspace after every turn and before it stops, under a lease",
        parents=[agent],
    )
    c.add_argument("folder", type=Path)
    c.add_argument("--holder", required=True, help="a name of this pod alone")
    c.add_argument(
        "--turns", type=Path, required=True, help="the file the agent's hook writes after a turn"
    )
    c.add_argument("--fence-file", type=Path, required=True)
    c.add_argument("--lease-seconds", type=int, default=30)
    c.add_argument("--conversation", action="store_true", help="also save the transcript, sealed")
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
        "--ignore", action="append", default=[], metavar="NAME", help="keep what the folder holds"
    )
    c.add_argument("--json", action="store_true", help="print what was done, with its times")
    c.add_argument(
        "--max-bytes", type=int, default=MOST_BYTES, help="refuse a snapshot that holds more"
    )
    c = command(
        "mount",
        _mount,
        "Show a snapshot as a folder that fetches each file when it is read",
        parents=[client],
    )
    c.add_argument("snapshot")
    c.add_argument("folder", type=Path)
    c.add_argument(
        "--cache", type=Path, help="where the files are kept, by default beside the folder"
    )
    c.add_argument("--no-fill", action="store_true", help="fetch nothing before it is asked for")
    command("log", _log, "List a workspace's snapshots", parents=[client])
    c = command("diff", _diff, "List what differs between two snapshots", parents=[client])
    c.add_argument("old")
    c.add_argument("new")
    c = command("fork", _fork, "Start other workspaces from a snapshot", parents=[client])
    c.add_argument("snapshot")
    c.add_argument("into", nargs="+", metavar="workspace")
    c = command("rm", _delete, "Delete a snapshot", parents=[client])
    c.add_argument("snapshot")
    c = command("prune", _prune, "Delete old snapshots by a rule", parents=[client])
    c.add_argument(
        "--keep-last", type=_positive, required=True, metavar="N", help="the newest N turns"
    )
    c.add_argument(
        "--keep-daily", type=int, default=0, metavar="D", help="and the last of each of D days"
    )
    c.add_argument("--dry-run", action="store_true", help="only say what would go")
    c = command("pin", _pin, "Have prune keep a snapshot", parents=[client])
    c.add_argument("snapshot")
    c.add_argument("--undo", action="store_true", help="no longer keep it")
    c = command("quota", _quota, "Show or set what the tenant of CARRYON_KEY may store")
    c.add_argument(
        "bytes",
        nargs="?",
        type=_limit,
        help="the new limit, 0 for none, or 'default'; a new key becomes a new tenant",
    )
    command("keygen", _keygen, "Print a new secret for CARRYON_SECRET")
    c = command("serve", _serve, "Run the service")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8080)
    c = command("gc", _collect, "Remove stored data that no snapshot needs")
    c.add_argument("--older-than", type=float, default=24, metavar="HOURS")
    c.add_argument(
        "--repack-below",
        type=float,
        default=80,
        metavar="PERCENT",
        help="write a pack again when less of it than this is needed; 0 for never",
    )
    c.add_argument(
        "--keep-moved",
        type=float,
        default=24,
        metavar="HOURS",
        help="how long a pack written again stays, for restores and mounts that are reading it",
    )
    c = command("check", _check, "Find snapshots that lost data, and data that nothing needs")
    c.add_argument("--data", action="store_true", help="read every pack and verify its hashes")
    return parser


if __name__ == "__main__":
    main()
