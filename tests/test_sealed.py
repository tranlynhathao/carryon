import contextlib
import os
from pathlib import Path

import pytest
import zstandard

from carryon import packs
from carryon.chunks import digest
from carryon.packs import CorruptError
from carryon.remote import Remote
from carryon.restore import restore
from carryon.save import save
from carryon.sealed import Sealed

from .memory import MemoryRemote
from .test_roundtrip import age, picture, root  # noqa: F401

SECRET, OTHER = os.urandom(32), os.urandom(32)


def test_an_encrypted_workspace_comes_back(root: Path, tmp_path: Path, remote: Remote) -> None:  # noqa: F811
    sealed = Sealed(remote, SECRET)
    age(root)
    first = save(root, sealed)
    restore(tmp_path / "back", sealed, first.snapshot)
    assert picture(tmp_path / "back") == picture(root)
    again = save(root, sealed)
    assert (again.sent, again.snapshot) == (0, first.snapshot)


def stored(store: MemoryRemote) -> bytes:
    """Everything the store holds, with whatever can be decompressed decompressed."""
    parts = [*store.packs.values(), *store.manifests.values()]
    for p in store.places.values():
        with contextlib.suppress(zstandard.ZstdError, CorruptError):
            parts.append(packs.decompress(store.fetch(p.pack, p.start, p.length), 1 << 30))
    return b"".join(parts)


def test_the_store_learns_neither_names_nor_contents(tmp_path: Path) -> None:
    plain, store, work = MemoryRemote(), MemoryRemote(), tmp_path / "work"
    work.mkdir()
    (work / "payroll.csv").write_bytes(b"the salary of everyone")
    save(work, plain)
    assert b"salary" in stored(plain)  # the search does find what is not sealed
    save(tmp_path / "work", Sealed(store, SECRET))
    assert b"payroll" not in stored(store)
    assert b"salary" not in stored(store)
    assert digest(b"the salary of everyone") not in store.places


@pytest.mark.parametrize("secret", [OTHER, None])
def test_without_the_secret_nothing_is_restored(tmp_path: Path, secret: bytes | None) -> None:
    store, work = MemoryRemote(), tmp_path / "work"
    work.mkdir()
    (work / "a").write_text("a")
    snapshot = save(work, Sealed(store, SECRET)).snapshot
    with pytest.raises(CorruptError):
        restore(tmp_path / "back", Sealed(store, secret) if secret else store, snapshot)
    assert not (tmp_path / "back").exists()


def test_data_changed_in_the_store_is_refused(tmp_path: Path) -> None:
    store, work = MemoryRemote(), tmp_path / "work"
    work.mkdir()
    (work / "a").write_text("a")
    sealed = Sealed(store, SECRET)
    snapshot = save(work, sealed).snapshot
    for name, body in store.packs.items():
        store.packs[name] = body[:-1] + bytes([body[-1] ^ 1])
    with pytest.raises(CorruptError):
        restore(tmp_path / "back", sealed, snapshot)
