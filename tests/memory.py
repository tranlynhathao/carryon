"""A store in memory, which counts what is asked of it."""

from collections.abc import Collection

from carryon.remote import MissingChunksError, Pack, Place
from carryon.tree import Manifest
from carryon.wire import SnapshotInfo, snapshot_id


class MemoryRemote:
    def __init__(self, workspace: str = "") -> None:
        self.workspace = workspace
        self.packs: dict[bytes, bytes] = {}
        self.places: dict[bytes, Place] = {}
        self.manifests: dict[str, bytes] = {}
        self.log: list[SnapshotInfo] = []

    def missing(self, chunks: Collection[bytes]) -> set[bytes]:
        return set(chunks) - self.places.keys()

    def renew(self, snapshot: str) -> bool:
        return snapshot in self.manifests

    def upload(self, pack: Pack) -> None:
        self.packs[pack.id] = pack.body
        self.places.update(pack.places)

    def commit(self, manifest: bytes, parent: str = "", note: str = "", base: bytes = b"") -> str:
        needed = {c for f in Manifest.decode(manifest).files() for c in f.chunks}
        if lost := self.missing(needed):
            raise MissingChunksError(lost)
        if parent and self.manifests.get(parent) == manifest:
            return parent
        snapshot = snapshot_id(self.workspace, parent, manifest)
        if snapshot not in self.manifests:
            self.manifests[snapshot] = manifest
            files = sum(1 for _ in Manifest.decode(manifest).files())
            self.log.insert(0, SnapshotInfo(snapshot, files, 0, 0.0, parent, note))
        return snapshot

    def snapshots(self) -> list[SnapshotInfo]:
        return list(self.log)

    def manifest(self, snapshot: str, base: tuple[str, bytes] = ("", b"")) -> bytes:
        return self.manifests[snapshot]

    def locate(self, chunks: Collection[bytes]) -> dict[bytes, Place]:
        return {c: self.places[c] for c in chunks}

    def unseal(self, frame: bytes | memoryview) -> bytes | memoryview:
        return frame

    def fetch(self, pack: bytes, start: int, length: int) -> bytes:
        return self.packs[pack][start : start + length]
