"""A store in memory, which counts what is asked of it."""

from collections.abc import Collection

from carryon.chunks import digest
from carryon.remote import MissingChunksError, Pack, Place
from carryon.tree import Manifest


class MemoryRemote:
    def __init__(self) -> None:
        self.packs: dict[bytes, bytes] = {}
        self.places: dict[bytes, Place] = {}
        self.manifests: dict[str, bytes] = {}

    def missing(self, chunks: Collection[bytes]) -> set[bytes]:
        return set(chunks) - self.places.keys()

    def upload(self, pack: Pack) -> None:
        self.packs[pack.id] = pack.body
        self.places.update(pack.places)

    def commit(self, manifest: bytes) -> str:
        needed = {c for f in Manifest.decode(manifest).files() for c in f.chunks}
        if lost := self.missing(needed):
            raise MissingChunksError(lost)
        snapshot = digest(manifest).hex()[:16]
        self.manifests[snapshot] = manifest
        return snapshot

    def manifest(self, snapshot: str) -> bytes:
        return self.manifests[snapshot]

    def locate(self, chunks: Collection[bytes]) -> dict[bytes, Place]:
        return {c: self.places[c] for c in chunks}

    def unseal(self, frame: bytes | memoryview) -> bytes | memoryview:
        return frame

    def fetch(self, pack: bytes, start: int, length: int) -> bytes:
        return self.packs[pack][start : start + length]
