import os
import time
import uuid
from collections.abc import Iterator

import pytest
from psycopg_pool import ConnectionPool

from carryon.catalog import Catalog

pytestmark = pytest.mark.skipif(
    not os.environ.get("CARRYON_SERVICES"), reason="needs the services: docker compose up -d"
)
DATABASE = "postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon"


@pytest.fixture
def two() -> Iterator[tuple[Catalog, Catalog]]:
    """The catalogs of two service processes on one database."""
    with ConnectionPool(DATABASE, min_size=1) as one, ConnectionPool(DATABASE, min_size=1) as other:
        Catalog(one).migrate()
        yield Catalog(one), Catalog(other)


def tenant(catalog: Catalog) -> int:
    key = uuid.uuid4().hex
    catalog.add_tenant(key)
    found = catalog.tenant(key)
    assert found is not None
    return found


def test_a_tenant_gets_its_burst_once_whichever_process_it_asks(
    two: tuple[Catalog, Catalog],
) -> None:
    first, second = two
    mine, theirs = tenant(first), tenant(first)
    assert [c.take(mine, 0.5, 3) for c in (first, second, first)] == [0, 0, 0]
    assert 1.5 < second.take(mine, 0.5, 3) <= 2  # one more every two seconds
    assert 1.5 < first.take(mine, 0.5, 3) <= 2  # asking while held back costs nothing
    assert second.take(theirs, 0.5, 3) == 0  # another tenant has its own


def test_room_comes_back_with_time_and_no_more_than_the_burst(
    two: tuple[Catalog, Catalog],
) -> None:
    first, second = two
    mine = tenant(first)
    assert [first.take(mine, 5, 2), second.take(mine, 5, 2)] == [0, 0]
    wait = first.take(mine, 5, 2)
    assert 0 < wait <= 0.2
    time.sleep(wait + 0.02)
    assert second.take(mine, 5, 2) == 0
    time.sleep(1)  # a long pause gives no more than the burst
    assert [first.take(mine, 5, 2) == 0 for _ in range(3)] == [True, True, False]
