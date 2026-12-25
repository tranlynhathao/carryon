"""Only on the profiling branch: add the tenant of CARRYON_KEY."""

import os

from psycopg_pool import ConnectionPool

from .catalog import Catalog

with ConnectionPool(os.environ["DATABASE_URL"], min_size=1) as pool:
    catalog = Catalog(pool)
    catalog.migrate()
    catalog.add_tenant(os.environ["CARRYON_KEY"])
