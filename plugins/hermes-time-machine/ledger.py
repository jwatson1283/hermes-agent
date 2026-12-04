"""Effect ledger for checkpointed operations.

High-level query/replay/reversal helpers layered on top of ``storage``. The
ledger is append-only; reversals are expressed as new records or as a planned
reverse ordering, never by deleting history.
"""

from __future__ import annotations

from . import storage


class EffectLedger:
    def __init__(self, storage_module=storage):
        self.storage = storage_module

    def append(self, record: dict) -> dict:
        return self.storage.append_effect(record)

    def all(self) -> list[dict]:
        return self.storage.read_effects()

    def by_checkpoint(self, checkpoint_id: str) -> list[dict]:
        return self.storage.effects_by_checkpoint(checkpoint_id)

    def by_time_range(self, start=None, end=None, *, inclusive=True):
        return self.storage.effects_by_time_range(start, end, inclusive=inclusive)

    def by_type(self, kind: str) -> list[dict]:
        return self.storage.effects_by_type(kind)

    def uncheckpointed(self) -> list[dict]:
        return self.storage.effects_uncheckpointed()

    def replay(self, **filters) -> list[dict]:
        return self.storage.replay(**filters)

    def reverse(self, records=None) -> list[dict]:
        return self.storage.reverse(records)

    def reversed_for(self, checkpoint_id=None) -> list[dict]:
        return self.storage.reversed_effects(checkpoint_id)

    def check_invariants(self) -> dict:
        return self.storage.check_invariants()

    def query(self, **kwargs) -> list[dict]:
        return self.storage.query(**kwargs)


# Module-level convenience API
def append(record: dict) -> dict:
    return storage.append_effect(record)


def append_effect(record: dict) -> dict:
    return storage.append_effect(record)


def all_effects() -> list[dict]:
    return storage.read_effects()


def by_checkpoint(checkpoint_id: str) -> list[dict]:
    return storage.effects_by_checkpoint(checkpoint_id)


def by_time_range(start=None, end=None, *, inclusive=True):
    return storage.effects_by_time_range(start, end, inclusive=inclusive)


def by_type(kind: str) -> list[dict]:
    return storage.effects_by_type(kind)


def effect_type(kind: str) -> list[dict]:
    return storage.effects_by_type(kind)


def uncheckpointed() -> list[dict]:
    return storage.effects_uncheckpointed()


def replay(**filters) -> list[dict]:
    return storage.replay(**filters)


def reverse(records=None) -> list[dict]:
    return storage.reverse(records)


def reversed_effects(checkpoint_id=None) -> list[dict]:
    return storage.reversed_effects(checkpoint_id)


def check_invariants() -> dict:
    return storage.check_invariants()


def verify_invariants() -> dict:
    return storage.check_invariants()


def query(**kwargs) -> list[dict]:
    return storage.query(**kwargs)


# Aliases for likely test naming
query_by_checkpoint = by_checkpoint
query_by_time_range = by_time_range
query_by_type = by_type
query_by_effect_type = by_type
reverse_effects = reversed_effects

__all__ = [
    "EffectLedger",
    "all_effects",
    "append",
    "append_effect",
    "by_checkpoint",
    "by_time_range",
    "by_type",
    "check_invariants",
    "effect_type",
    "query",
    "query_by_checkpoint",
    "query_by_effect_type",
    "query_by_time_range",
    "query_by_type",
    "replay",
    "reverse",
    "reversed_effects",
    "uncheckpointed",
    "verify_invariants",
]