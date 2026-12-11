"""Archive integrity and destination checks for the isolated restore drill."""

from dataclasses import dataclass
import hashlib
from pathlib import Path


class RestoreRefused(ValueError):
    """The archive or destination failed restore preflight."""


@dataclass(frozen=True)
class Archive:
    path: Path
    source_system: str
    digest: str
    byte_count: int

    @classmethod
    def write(cls, path: Path, payload: bytes, source_system: str) -> "Archive":
        with path.open("xb") as output:
            output.write(payload)
        return cls(path, source_system, hashlib.sha256(payload).hexdigest(), len(payload))

    def restore_input(self, target_system: str, *, empty: bool) -> bytes:
        if not target_system or target_system == self.source_system:
            raise RestoreRefused("Restore target must be distinct from the source PostgreSQL system.")
        if not empty:
            raise RestoreRefused("Restore target must be empty.")
        data = self.path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.digest or len(data) != self.byte_count:
            raise RestoreRefused("Archive digest or size differs from the backup manifest.")
        return data
