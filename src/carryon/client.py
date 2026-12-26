"""A Remote that talks to the service, and to the object store it signs URLs for."""

from __future__ import annotations

import contextlib
import random
import threading
import time
from collections.abc import Collection
from typing import TypeVar
from urllib.parse import quote, urlencode

import httpx
import msgspec

from .delta import Delta, StaleBaseError, apply, between
from .packs import CorruptError, compress, decompress
from .remote import MissingChunksError, Pack, Place
from .wire import Committed, Located, NewPack, Problem, SnapshotInfo, Upload

TRIES = 5
PATIENCE = 120.0  # seconds a request waits, in all, for a service that says it is asked too often
T = TypeVar("T")


class ServiceError(RuntimeError):
    """The service or the store refused a request."""


class QuotaExceededError(ServiceError):
    """The tenant may not store more. Delete snapshots and collect garbage to make room."""


class LeasedError(ServiceError):
    """The workspace is another's to write."""


class RateLimitedError(ServiceError):
    """The service went on saying that the tenant asks too often."""


class HttpRemote:
    def __init__(self, url: str, key: str, workspace: str, *, connections: int = 32) -> None:
        limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
        timeout = httpx.Timeout(60, connect=10)
        self._api = httpx.Client(
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
            limits=limits,
            timeout=timeout,
        )
        self._store = httpx.Client(limits=limits, timeout=timeout)  # never sees the key
        self.workspace = workspace
        self.fence: int | None = None
        """The token of the lease this writer holds: a commit is refused once another has it."""
        self._workspace = quote(workspace, safe="")
        self._urls: dict[bytes, str] = {}
        self._chunk_of: dict[bytes, bytes] = {}
        self._lock = threading.Lock()

    def close(self) -> None:
        self._api.close()
        self._store.close()

    def missing(self, chunks: Collection[bytes]) -> set[bytes]:
        return self._ask("POST", "/v1/chunks/missing", set[bytes], b"".join(chunks))

    def renew(self, snapshot: str) -> bool:
        return self._ask("POST", f"/v1/snapshots/{quote(snapshot, safe='')}/renew", bool)

    def upload(self, pack: Pack) -> None:
        sizes = msgspec.msgpack.encode([len(pack.body)])
        upload = self._ask("POST", "/v1/uploads", list[Upload], sizes)[0]
        _send(self._store, "PUT", upload.url, pack.body)
        new = NewPack(pack.id, upload.object, len(pack.body), pack.places)
        _send(self._api, "POST", "/v1/packs", msgspec.msgpack.encode(new))

    def commit(self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b"") -> str:
        path = f"/v1/workspaces/{self._workspace}/snapshots"
        said = {"parent": parent, "note": note}
        if self.fence is not None:
            said["fence"] = str(self.fence)
        if parent and base:
            packed = compress(msgspec.msgpack.encode(between(base, manifest)))
            with contextlib.suppress(ServiceError):  # the service no longer has the base
                url = f"{path}?{urlencode(said | {'delta': '1'})}"
                return self._ask("POST", url, Committed, packed).snapshot
        return self._ask(
            "POST", f"{path}?{urlencode(said)}", Committed, compress(manifest)
        ).snapshot

    def lease(self, holder: str, seconds: int, token: int | None = None) -> int:
        """Take the workspace for `seconds`, or renew it under `token`; the lease's token."""
        said = {"holder": holder, "seconds": seconds} | ({"token": token} if token else {})
        return self._ask("POST", f"/v1/workspaces/{self._workspace}/lease?{urlencode(said)}", int)

    def release(self, holder: str) -> None:
        said = urlencode({"holder": holder})
        _send(self._api, "DELETE", f"/v1/workspaces/{self._workspace}/lease?{said}")

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        path = f"/v1/snapshots/{quote(snapshot, safe='')}"
        since, known = base
        if since and known:
            with contextlib.suppress(ServiceError, StaleBaseError):
                packed = self._ask("GET", f"{path}/since/{quote(since, safe='')}", bytes)
                delta = msgspec.msgpack.decode(decompress(packed, 1 << 30), type=Delta)
                return apply(known, delta)
        return decompress(self._ask("GET", path, bytes), 1 << 30)

    def snapshots(self) -> list[SnapshotInfo]:
        return self._ask("GET", f"/v1/workspaces/{self._workspace}/snapshots", list[SnapshotInfo])

    def pin(self, snapshot: str, pinned: bool = True) -> None:
        """Have retention leave a snapshot alone, or no longer."""
        method = "PUT" if pinned else "DELETE"
        _send(self._api, method, f"/v1/snapshots/{quote(snapshot, safe='')}/pin")

    def delete(self, snapshot: str) -> None:
        _send(self._api, "DELETE", f"/v1/snapshots/{quote(snapshot, safe='')}")

    def locate(self, chunks: Collection[bytes]) -> dict[bytes, Place]:
        found = self._ask("POST", "/v1/chunks/locate", Located, b"".join(chunks))
        with self._lock:
            self._urls |= found.urls
            self._chunk_of |= {place.pack: chunk for chunk, place in found.places.items()}
        return found.places

    def fetch(self, pack: bytes, start: int, length: int) -> bytearray:
        wanted = {"Range": f"bytes={start}-{start + length - 1}"}
        body = bytearray(length)
        try:
            _send(self._store, "GET", self._urls[pack], headers=wanted, into=body)
        except ServiceError:  # the URL may have expired
            self.locate([self._chunk_of[pack]])
            _send(self._store, "GET", self._urls[pack], headers=wanted, into=body)
        return body

    def unseal(self, frame: bytes | memoryview) -> bytes | memoryview:
        return frame

    def _ask(self, method: str, path: str, kind: type[T], body: bytes = b"") -> T:
        reply = _send(self._api, method, path, body)
        return msgspec.msgpack.decode(reply.content, type=kind)


def _send(
    client: httpx.Client,
    method: str,
    url: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    into: bytearray | None = None,
) -> httpx.Response:
    """Every request can be repeated, so a dropped connection or a busy server is tried again.

    With `into`, a successful answer is put there and must fill it exactly.

    httpx's requests and responses refer to themselves and are freed only now and then. So that
    packs do not pile up in memory meanwhile, neither is left holding one.
    """
    sized = {"Content-Length": str(len(body))} | (headers or {})
    left, held, refused = TRIES, 0.0, 0
    while True:
        left -= 1
        try:
            content = iter([body]) if body else b""  # an iterator lets go of the body once sent
            request = client.build_request(method, url, content=content, headers=sized)
            reply = client.send(request, stream=True)
            try:
                if into is not None and reply.is_success:
                    _fill(into, reply)
                else:
                    reply.read()
            finally:
                reply.close()
        except httpx.TransportError:
            if not left:
                raise
        else:
            if reply.is_success:
                return reply
            if reply.status_code == 429 and held < PATIENCE:
                # Not a failure: the service says when to come back, and that is when.
                # Others are held back too and were told the same moment: each time it is
                # refused, a request spreads further from them.
                left, refused = left + 1, refused + 1
                pause = max(0.01, _told_to_wait(reply)) + random.uniform(
                    0, min(4.0, 0.05 * 2**refused)
                )
                held += pause
                time.sleep(pause)
                continue
            if not left or reply.status_code not in (500, 502, 503, 504):
                raise _error(reply)
        time.sleep(random.uniform(0, 0.1 * 2 ** (TRIES - left)))


def _told_to_wait(reply: httpx.Response) -> float:
    for header, unit in (("Retry-After-Ms", 1000), ("Retry-After", 1)):
        with contextlib.suppress(KeyError, ValueError):
            return min(float(reply.headers[header]) / unit, 60.0)
    return 1.0


def _fill(into: bytearray, reply: httpx.Response) -> None:
    at = 0
    for part in reply.iter_bytes():
        if at + len(part) > len(into):
            raise CorruptError(f"asked for {len(into)} bytes of a pack and got more")
        into[at : at + len(part)] = part
        at += len(part)
    if at != len(into):
        raise CorruptError(f"asked for {len(into)} bytes of a pack and got {at}")


def _error(reply: httpx.Response) -> Exception:
    try:
        problem = msgspec.msgpack.decode(reply.content, type=Problem)
    except msgspec.DecodeError:
        return ServiceError(f"{reply.request.url.host} answered {reply.status_code}")
    if problem.missing:
        return MissingChunksError(problem.missing)
    if reply.status_code == 429:
        return RateLimitedError(problem.message)
    if reply.status_code == 423:
        return LeasedError(problem.message)
    if reply.status_code == 507:
        return QuotaExceededError(problem.message)
    if reply.status_code >= 500 and (number := reply.headers.get("x-request-id")):
        return ServiceError(f"{problem.message} (request {number})")
    return ServiceError(problem.message)
