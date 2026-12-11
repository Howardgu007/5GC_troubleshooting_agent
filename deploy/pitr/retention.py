"""Dry-run retention decisions for the fixture's declared WAL chains."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Chain:
    name: str
    verified: bool
    required_wal: frozenset[str]


def retention_plan(newest_first: list[Chain], available: set[str]) -> dict:
    """Retain two complete verified chains, including their shared WAL and history files."""
    retained = []
    protected = set()
    unusable = {}
    obsolete = set()
    for chain in newest_first:
        missing = chain.required_wal - available
        if missing or not chain.verified or not chain.required_wal:
            unusable[chain.name] = sorted(missing) or ["verification missing"]
            # An incomplete or unverified chain does not authorize scrubbing its files.
            protected.update(chain.required_wal & available)
        elif len(retained) < 2:
            retained.append(chain.name)
            protected.update(chain.required_wal)
        else:
            obsolete.update(chain.required_wal)
    return {
        "retained": retained,
        "protected": sorted(protected),
        "unusable": unusable,
        "candidates": sorted(obsolete - protected) if len(retained) == 2 else [],
    }
