"""The HTTP service. It keeps the catalog and signs URLs; file contents never pass through it."""

from __future__ import annotations

import hmac
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import boto3
import msgspec
from botocore.config import Config
from botocore.exceptions import ClientError
from psycopg_pool import ConnectionPool, PoolTimeout
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from .catalog import BaseGoneError, Catalog, LeasedError, OverQuotaError, UnknownObjectError
from .chunks import LARGEST, digest
from .delta import Delta, StaleBaseError, apply, between
from .packs import (
    LARGEST_COMPRESSED,
    LARGEST_FRAME,
    LARGEST_PACK,
    CorruptError,
    compress,
    decompress,
)
from .remote import MissingChunksError
from .tree import MOST_BYTES, MOST_ENTRIES, Manifest, TooLargeError, UnsafeManifestError
from .wire import Committed, Located, NewPack, Problem, Upload, snapshot_id

LARGEST_BODY = 64 << 20
LARGEST_MANIFEST = 512 << 20  # once decompressed
URL_LIFE = 3600  # seconds
MOST_UPLOADS = 1000
LONGEST_NOTE = 500
LONGEST_HOLDER = 200
LONGEST_LEASE = 3600  # seconds
REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
BUCKETS = (0.005, 0.02, 0.1, 0.5, 2.0, 10.0)  # seconds, of the request histogram
log = logging.getLogger("carryon")


@dataclass(frozen=True)
class Settings:
    database: str
    s3_endpoint: str
    s3_access_key: str
    s3_secret_key: str
    bucket: str = "carryon"
    s3_public_endpoint: str = ""
    """Where clients reach the store, if that is not where the server does."""
    max_bytes: int = MOST_BYTES
    """The most the files of one snapshot may hold."""
    max_entries: int = MOST_ENTRIES
    quota_bytes: int = 0
    """The most a tenant may store, unless it has a limit of its own; 0 for no limit."""
    rate: float = 0
    """Requests a second a tenant may make; 0 for no limit."""
    burst: int = 0
    """Requests it may make at once after a pause; by default as many as in one second."""
    metrics_key: str = ""
    """What a request for /metrics has to show; without one there is no /metrics."""


class Refused(Exception):  # noqa: N818
    def __init__(self, status: int, message: str, missing: list[bytes] | None = None) -> None:
        self.status, self.problem = status, Problem(message, missing or [])


class Metrics:
    """What this process has answered, in the text format Prometheus reads."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.answered: dict[tuple[str, int], int] = {}
        self.spent: dict[str, list[float]] = {}  # a count for each bucket, then count and sum

    def count(self, operation: str, status: int, seconds: float) -> None:
        with self.lock:
            key = operation, status
            self.answered[key] = self.answered.get(key, 0) + 1
            spent = self.spent.setdefault(operation, [0.0] * (len(BUCKETS) + 2))
            for i, most in enumerate(BUCKETS):
                spent[i] += seconds <= most
            spent[-2] += 1
            spent[-1] += seconds

    def lines(self, totals: dict[str, int]) -> Iterator[str]:
        with self.lock:
            answered = sorted(self.answered.items())
            spent = sorted((name, list(values)) for name, values in self.spent.items())
        yield "# TYPE carryon_requests_total counter"
        for (operation, status), n in answered:
            yield f'carryon_requests_total{{operation="{operation}",status="{status}"}} {n}'
        yield "# TYPE carryon_request_seconds histogram"
        for operation, values in spent:
            name = f'carryon_request_seconds_bucket{{operation="{operation}",le='
            for most, below in zip((*BUCKETS, "+Inf"), values, strict=False):
                yield f'{name}"{most}"}} {below:.0f}'
            yield f'carryon_request_seconds_count{{operation="{operation}"}} {values[-2]:.0f}'
            yield f'carryon_request_seconds_sum{{operation="{operation}"}} {values[-1]:.6f}'
        for name, value in totals.items():  # read from the database, the same in every process
            yield f"# TYPE carryon_{name} gauge"
            yield f"carryon_{name} {value}"


class Store:
    """Objects in S3."""

    def __init__(self, settings: Settings) -> None:
        def client(endpoint: str) -> Any:
            return boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=settings.s3_access_key,
                aws_secret_access_key=settings.s3_secret_key,
                region_name="us-east-1",
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    max_pool_connections=40,  # as many as threads that serve requests
                ),
            )

        self.s3 = client(settings.s3_endpoint)
        self.signer = client(settings.s3_public_endpoint or settings.s3_endpoint)
        self.bucket = settings.bucket

    def create_bucket(self) -> None:
        try:
            self.s3.create_bucket(Bucket=self.bucket)
        except ClientError as e:
            if e.response["Error"]["Code"] not in (
                "BucketAlreadyOwnedByYou",
                "BucketAlreadyExists",
            ):
                raise

    def url(self, method: str, name: str, size: int | None = None) -> str:
        """A link to one object. With `size`, the store takes a body of that length only."""
        params: dict[str, object] = {"Bucket": self.bucket, "Key": name}
        if size is not None:
            params["ContentLength"] = size
        return str(self.signer.generate_presigned_url(method, Params=params, ExpiresIn=URL_LIFE))

    def size(self, name: str) -> int | None:
        try:
            return int(self.s3.head_object(Bucket=self.bucket, Key=name)["ContentLength"])
        except ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return None
            raise

    def write(self, name: str, data: bytes) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=name, Body=data)

    def read(self, name: str) -> bytes:
        return bytes(self.s3.get_object(Bucket=self.bucket, Key=name)["Body"].read())

    def find(self, name: str) -> bytes | None:
        try:
            return self.read(name)
        except ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return None
            raise

    def every(self) -> Iterator[tuple[str, int]]:
        """The name and size of each object."""
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket):
            for found in page.get("Contents", []):
                yield found["Key"], found["Size"]

    def remove(self, names: list[str]) -> None:
        gone = self.s3.delete_objects(
            Bucket=self.bucket, Delete={"Objects": [{"Key": n} for n in names], "Quiet": True}
        )
        if gone.get("Errors"):
            raise RuntimeError(f"could not remove {len(gone['Errors'])} objects")


def create_app(settings: Settings, *, bootstrap_key: str = "") -> Starlette:
    pool = ConnectionPool(settings.database, min_size=2, max_size=16, open=True)
    catalog, store = Catalog(pool, quota=settings.quota_bytes), Store(settings)
    catalog.migrate()
    beside = ThreadPoolExecutor(8)  # work a request does while it waits for something else
    store.create_bucket()
    if bootstrap_key:
        catalog.add_tenant(bootstrap_key)

    def admit(key: str) -> tuple[int | None, float]:
        """The tenant of a key, and the seconds it has to wait before it may ask."""
        tenant = catalog.tenant(key)
        if tenant is None or settings.rate <= 0:
            return tenant, 0.0
        return tenant, catalog.take(tenant, settings.rate, settings.burst)

    metrics = Metrics()

    def handler(work: Callable[[int, Request, bytes], object]) -> Any:
        """Run `work` for the tenant of the request, in a thread, and encode what it returns."""
        operation = work.__name__

        async def serve(request: Request, who: list[int]) -> Response:
            try:
                scheme, _, key = request.headers.get("authorization", "").partition(" ")
                known = scheme.lower() == "bearer" and key
                tenant, wait = await run_in_threadpool(admit, key) if known else (None, 0.0)
                if tenant is None:
                    raise Refused(401, "unknown API key")
                who.append(tenant)
                if wait:
                    # Told before the body is read: a client that is held back costs little.
                    reply = _reply(Problem("too many requests, try again shortly"), 429)
                    reply.headers["Retry-After"] = str(math.ceil(wait))
                    reply.headers["Retry-After-Ms"] = str(math.ceil(wait * 1000))
                    return reply
                body = await _read(request)
                result = await run_in_threadpool(work, tenant, request, body)
            except Refused as e:
                return _reply(e.problem, e.status)
            except PoolTimeout:
                return _reply(Problem("the service is busy, try again"), 503)
            except TooLargeError as e:
                return _reply(Problem(str(e)), 413)
            except OverQuotaError as e:
                return _reply(Problem(str(e)), 507)
            except LeasedError as e:
                return _reply(Problem(str(e)), 423)
            except MissingChunksError as e:
                return _reply(Problem(str(e), sorted(e.chunks)), 409)
            except (UnsafeManifestError, CorruptError, msgspec.DecodeError) as e:
                return _reply(Problem(str(e)), 422)
            return _reply(result, 200)

        async def answer(request: Request) -> Response:
            """One line in the log for each request, under an id that the client is told."""
            asked = request.headers.get("x-request-id", "")
            number = asked if REQUEST_ID.fullmatch(asked) else uuid.uuid4().hex[:16]
            start, who = time.perf_counter(), list[int]()
            try:
                reply = await serve(request, who)
            except Exception:
                log.exception("request=%s operation=%s failed", number, operation)
                reply = _reply(Problem(f"the service failed, see its log for {number}"), 500)
            seconds = time.perf_counter() - start
            metrics.count(operation, reply.status_code, seconds)
            log.info(
                "request=%s operation=%s status=%d tenant=%s ms=%.1f",
                number,
                operation,
                reply.status_code,
                who[0] if who else "-",
                1000 * seconds,
            )
            reply.headers["X-Request-Id"] = number
            return reply

        return answer

    def missing(tenant: int, _: Request, body: bytes) -> object:
        return catalog.missing(tenant, _ids(body))

    def start_uploads(tenant: int, _: Request, body: bytes) -> object:
        sizes = msgspec.msgpack.decode(body, type=list[int])
        if not 0 < len(sizes) <= MOST_UPLOADS:
            raise Refused(422, f"ask for 1 to {MOST_UPLOADS} uploads")
        if not all(0 < size <= LARGEST_PACK for size in sizes):
            raise Refused(413, f"a pack may have {LARGEST_PACK} bytes")
        names = catalog.start_uploads(tenant, sizes)
        return [
            Upload(name, store.url("put_object", name, size))
            for name, size in zip(names, sizes, strict=True)
        ]

    def add_pack(tenant: int, _: Request, body: bytes) -> object:
        pack = msgspec.msgpack.decode(body, type=NewPack)
        if any(len(i) != 32 for i in (pack.id, *pack.places)):
            raise Refused(422, "ids have 32 bytes")
        if not 0 < pack.size <= LARGEST_PACK:
            raise Refused(413, f"a pack may have {LARGEST_PACK} bytes")
        if any(
            min(p.start, p.length, p.offset, p.size) < 0
            or p.start + p.length > pack.size
            or p.length > LARGEST_COMPRESSED
            or p.size > LARGEST
            or p.offset + p.size > LARGEST_FRAME
            for p in pack.places.values()
        ):
            raise Refused(422, "a chunk lies outside its pack or is too large")
        if not pack.object.startswith(f"{tenant}/"):
            raise Refused(404, "no such upload")
        if store.size(pack.object) != pack.size:
            raise Refused(409, "the upload is not complete")
        try:
            catalog.add_pack(tenant, pack)
        except UnknownObjectError:
            raise Refused(404, "no such upload") from None
        return None

    def locate(tenant: int, _: Request, body: bytes) -> object:
        places, objects = catalog.locate(tenant, _ids(body))
        return Located(places, {p: store.url("get_object", o) for p, o in objects.items()})

    def commit(tenant: int, request: Request, body: bytes) -> object:
        raw = decompress(body, LARGEST_MANIFEST)
        parent = request.query_params.get("parent", "")[:64]
        if request.query_params.get("delta"):
            stored = catalog.manifest(tenant, parent)
            if stored is None:
                raise Refused(412, "the base is gone")
            base = whole(store, *stored)
            try:
                raw = apply(base, msgspec.msgpack.decode(raw, type=Delta))
            except StaleBaseError as e:
                raise Refused(412, str(e)) from None
            body = compress(raw)  # snapshots are stored whole
        manifest = Manifest.decode(raw)
        manifest.limit(entries=settings.max_entries, size=settings.max_bytes)
        workspace = request.path_params["workspace"]
        note = request.query_params.get("note", "")[:LONGEST_NOTE]
        fence = _number(request, "fence")
        tree = digest(raw)
        # Nothing changed since the snapshot this one follows: that one is the answer.
        if parent and catalog.tree(tenant, workspace, parent) == tree:
            return Committed(parent)
        # One tree after one parent is one snapshot, so a commit can be repeated.
        snapshot = snapshot_id(workspace, parent, raw)
        name = f"{tenant}/manifests/{uuid.uuid4().hex}"
        # The chunks are looked up while the manifest is being stored.
        checking = beside.submit(catalog.check, tenant, manifest)
        of = catalog.base_of(tenant, parent) if parent else ""
        smaller = _difference(store, of, raw, len(body)) if of else None
        # Room for the whole of it, which is what is written if the base goes meanwhile.
        catalog.expect(tenant, name, len(body))
        needed = checking.result()
        for kept, on in [(smaller, of), (body, "")] if smaller else [(body, "")]:
            store.write(name, kept)
            for left in (2, 1, 0):
                try:
                    catalog.commit(
                        tenant,
                        workspace,
                        snapshot,
                        manifest,
                        name,
                        needed,
                        parent=parent,
                        note=note,
                        tree=tree,
                        stored=len(kept),
                        fence=fence,
                        base=on,
                    )
                    return Committed(snapshot)
                except BaseGoneError:  # deleted this moment: store it whole
                    break
                except MissingChunksError:  # a pack was written again this moment: look again
                    if not left:
                        raise
                    needed = catalog.check(tenant, manifest)
        return Committed(snapshot)

    def take_lease(tenant: int, request: Request, _: bytes) -> object:
        holder, seconds = _holder(request), _number(request, "seconds") or 0
        if not 0 < seconds <= LONGEST_LEASE:
            raise Refused(422, f"a lease lasts 1 to {LONGEST_LEASE} seconds")
        workspace = request.path_params["workspace"]
        return catalog.lease(tenant, workspace, holder, seconds, _number(request, "token"))

    def release_lease(tenant: int, request: Request, _: bytes) -> object:
        catalog.release(tenant, request.path_params["workspace"], _holder(request))
        return None

    def manifest(tenant: int, request: Request, _: bytes) -> object:
        stored = catalog.manifest(tenant, request.path_params["snapshot"])
        if stored is None:
            raise Refused(404, "no such snapshot")
        name, base = stored
        return compress(whole(store, name, base)) if base else store.read(name)

    def since(tenant: int, request: Request, _: bytes) -> object:
        found = [catalog.manifest(tenant, request.path_params[p]) for p in ("base", "snapshot")]
        if not all(found):
            raise Refused(404, "no such snapshot")
        old, new = (whole(store, *stored) for stored in found if stored)
        return compress(msgspec.msgpack.encode(between(old, new)))

    def pin(tenant: int, request: Request, _: bytes) -> object:
        pinned = request.method == "PUT"
        if not catalog.pin(tenant, request.path_params["snapshot"], pinned):
            raise Refused(404, "no such snapshot")
        return None

    def renew(tenant: int, request: Request, _: bytes) -> object:
        return catalog.renew(tenant, request.path_params["snapshot"])

    def snapshots(tenant: int, request: Request, _: bytes) -> object:
        return catalog.snapshots(tenant, request.path_params["workspace"])

    def delete(tenant: int, request: Request, _: bytes) -> object:
        if not catalog.delete(tenant, request.path_params["snapshot"]):
            raise Refused(404, "no such snapshot")
        return None

    async def measured(request: Request) -> Response:
        shown = request.headers.get("authorization", "").encode()
        if not settings.metrics_key:
            return Response("no metrics key is set\n", 404)
        if not hmac.compare_digest(shown, f"Bearer {settings.metrics_key}".encode()):
            return Response("unknown key\n", 401)
        totals = await run_in_threadpool(catalog.totals)
        text = "".join(line + "\n" for line in metrics.lines(totals))
        return Response(text, media_type="text/plain; version=0.0.4")

    async def healthy(_: Request) -> Response:
        await run_in_threadpool(catalog.tenant, "")
        return Response("ok\n")

    app = Starlette(
        routes=[
            Route("/v1/chunks/missing", handler(missing), methods=["POST"]),
            Route("/v1/chunks/locate", handler(locate), methods=["POST"]),
            Route("/v1/uploads", handler(start_uploads), methods=["POST"]),
            Route("/v1/packs", handler(add_pack), methods=["POST"]),
            Route("/v1/workspaces/{workspace}/snapshots", handler(commit), methods=["POST"]),
            Route("/v1/workspaces/{workspace}/snapshots", handler(snapshots), methods=["GET"]),
            Route("/v1/workspaces/{workspace}/lease", handler(take_lease), methods=["POST"]),
            Route("/v1/workspaces/{workspace}/lease", handler(release_lease), methods=["DELETE"]),
            Route("/v1/snapshots/{snapshot}", handler(manifest), methods=["GET"]),
            Route("/v1/snapshots/{snapshot}/renew", handler(renew), methods=["POST"]),
            Route("/v1/snapshots/{snapshot}/pin", handler(pin), methods=["PUT", "DELETE"]),
            Route("/v1/snapshots/{snapshot}/since/{base}", handler(since), methods=["GET"]),
            Route("/v1/snapshots/{snapshot}", handler(delete), methods=["DELETE"]),
            Route("/healthz", healthy, methods=["GET"]),
            Route("/metrics", measured, methods=["GET"]),
        ]
    )
    app.state.catalog, app.state.store = catalog, store
    return app


def whole(store: Store, name: str, base: str) -> bytes:
    """A manifest as it was committed, however it is stored."""
    data = decompress(store.read(name), LARGEST_MANIFEST)
    if not base:
        return data
    old = decompress(store.read(base), LARGEST_MANIFEST)
    return apply(old, msgspec.msgpack.decode(data, type=Delta))


def _difference(store: Store, base: str, raw: bytes, full: int) -> bytes | None:
    """`raw` told as what differs from the manifest `base`, if that is worth it: under a quarter
    of the `full` bytes it takes whole. Each new whole one brings the differences down again."""
    packed = store.find(base)
    if packed is None:
        return None
    old = decompress(packed, LARGEST_MANIFEST)
    delta = between(old, raw)
    try:
        apply(old, delta)  # that it gives `raw` back, byte for byte
    except StaleBaseError:  # entries out of order: nothing to build on
        return None
    smaller = compress(msgspec.msgpack.encode(delta))
    return smaller if 4 * len(smaller) < full else None


def collect_garbage(catalog: Catalog, store: Store, older_than: timedelta) -> int:
    """Remove what no snapshot needs. Safe to stop at any point and to run twice at once."""
    count = 0
    while objects := catalog.collect(older_than):
        store.remove(objects)
        catalog.removed(objects)
        count += len(objects)
    return count


def _number(request: Request, name: str) -> int | None:
    said = request.query_params.get(name)
    if said is None:
        return None
    if not said.isdecimal() or len(said) > 18:
        raise Refused(422, f"{name} is a number")
    return int(said)


def _holder(request: Request) -> str:
    holder = request.query_params.get("holder", "")
    if not 0 < len(holder) <= LONGEST_HOLDER:
        raise Refused(422, f"a holder has a name of 1 to {LONGEST_HOLDER} letters")
    return holder


def _ids(body: bytes) -> set[bytes]:
    if len(body) % 32:
        raise Refused(422, "ids have 32 bytes")
    return {body[i : i + 32] for i in range(0, len(body), 32)}


async def _read(request: Request) -> bytes:
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > LARGEST_BODY:
            raise Refused(413, f"a body may have {LARGEST_BODY} bytes")
    return bytes(body)


def _reply(value: object, status: int) -> Response:
    return Response(msgspec.msgpack.encode(value), status, media_type="application/msgpack")
