import contextlib
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator

import pytest
import uvicorn
from starlette.applications import Starlette

from carryon.client import HttpRemote
from carryon.remote import Remote
from carryon.server import Settings, create_app

from .memory import MemoryRemote

SETTINGS = Settings(
    database="postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon",
    s3_endpoint="http://127.0.0.1:58334",
    s3_access_key="carryon-dev",
    s3_secret_key="carryon-dev-secret",
    bucket="carryon-test",
)

Connect = Callable[..., HttpRemote]


@pytest.fixture(scope="session")
def app() -> Starlette:
    if not os.environ.get("CARRYON_SERVICES"):
        pytest.skip("needs `make services` and CARRYON_SERVICES=1")
    return create_app(SETTINGS)


@contextlib.contextmanager
def serving(app: Starlette) -> Iterator[str]:
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    server.should_exit = True
    thread.join()


@pytest.fixture(scope="session")
def url(app: Starlette) -> Iterator[str]:
    with serving(app) as address:
        yield address


@pytest.fixture
def connect(app: Starlette, url: str) -> Iterator[Connect]:
    """Clients of a tenant that no other test shares, unless they ask with `key`."""
    mine, clients = uuid.uuid4().hex, []
    app.state.catalog.add_tenant(mine)

    def new(key: str = mine, workspace: str = "work") -> HttpRemote:
        clients.append(HttpRemote(url, key, workspace))
        return clients[-1]

    yield new
    for client in clients:
        client.close()


@pytest.fixture(params=["memory", "service"])
def remote(request: pytest.FixtureRequest) -> Remote:
    if request.param == "memory":
        return MemoryRemote()
    connect: Connect = request.getfixturevalue("connect")
    return connect()
