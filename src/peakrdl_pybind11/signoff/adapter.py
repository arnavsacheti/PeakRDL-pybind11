"""A raw-master adapter shared by build-free and native generated SoCs."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import product
from typing import Protocol

import numpy as np

from ..datadriven.database import (
    FIELD,
    MEMORY,
    ON_READ,
    ON_WRITE,
    REGISTER,
    RegisterDatabase,
)
from ..masters.base import AccessOp


class Master(Protocol):
    """Transport seam; no dependency on generated register classes."""

    def read(self, address: int, width: int) -> int: ...

    def write(self, address: int, value: int, width: int) -> None: ...

    def read_many(self, ops: Sequence[AccessOp]) -> Sequence[int]: ...

    def write_many(self, ops: Sequence[AccessOp]) -> None: ...


@dataclass(frozen=True)
class FieldSpec:
    name: str
    lsb: int
    width: int
    access: int
    on_read: str | None
    on_write: str | None
    reset: int | None
    sw: str
    singlepulse: bool

    @property
    def mask(self) -> int:
        return ((1 << self.width) - 1) << self.lsb


@dataclass(frozen=True)
class GroupSpec:
    """One register layout under one effective domain/skip policy."""

    type_id: int
    width: int
    fields: tuple[FieldSpec, ...]
    power_domains: tuple[str, ...]
    security_domains: tuple[str, ...]
    skip_reasons: tuple[str, ...]


Policy = tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]


def _inherit(database: RegisterDatabase, type_id: int, policy: Policy) -> Policy:
    annotations = database.type_metadata[type_id].get("signoff", {})
    power, security, skip = (
        tuple(sorted(set(previous) | ({str(annotations[name])} if name in annotations else set())))
        for previous, name in zip(policy, ("power_domain", "security_domain", "signoff_skip"), strict=True)
    )
    return power, security, skip


class SignoffAdapter:
    """Compact layout plus batched raw transport, with lazy evidence paths.

    For a native generated SoC, pass the same Python master that was attached
    through the generated module's ``wrap_master`` and the corresponding DB.
    No generated proxies are enumerated, and no native rebuild is needed.
    """

    def __init__(self, database: RegisterDatabase, master: Master, *, batch_size: int = 65536) -> None:
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        self.database, self.master, self.batch_size = database, master, batch_size
        self.groups: list[GroupSpec] = []
        group_ids: dict[GroupSpec, int] = {}
        cache: dict[tuple[int, Policy], tuple[np.ndarray, np.ndarray]] = {}

        def expand(type_id: int, inherited: Policy) -> tuple[np.ndarray, np.ndarray]:
            key = type_id, inherited
            if key in cache:
                return cache[key]
            row = database.types[type_id]
            policy = _inherit(database, type_id, inherited)
            if row["kind"] == REGISTER:
                fields = []
                for edge in database.child_rows(type_id):
                    field_id = int(edge["type"])
                    field = database.types[field_id]
                    if field["kind"] != FIELD:
                        continue
                    # A disabled/skipped field makes whole-register bus accesses
                    # unsafe too. Conservatively gate every sibling with it.
                    policy = _inherit(database, field_id, policy)
                    meta = database.type_metadata[field_id]
                    fields.append(
                        FieldSpec(
                            database.strings[int(edge["name"])],
                            int(field["lsb"]),
                            int(field["width"]),
                            int(field["access"]),
                            ON_READ[int(field["on_read"])],
                            ON_WRITE[int(field["on_write"])],
                            meta.get("reset"),
                            meta.get("sw", "na"),
                            meta.get("singlepulse", False),
                        )
                    )
                spec = GroupSpec(type_id, int(row["width"]) // 8, tuple(fields), *policy)
                if spec not in group_ids:
                    group_ids[spec] = len(self.groups)
                    self.groups.append(spec)
                return np.zeros(1, dtype=np.uint64), np.array([group_ids[spec]], dtype=np.uint32)
            parts = []
            for edge in database.child_rows(type_id):
                addresses, ids = expand(int(edge["type"]), policy)
                if not len(addresses):
                    continue
                count = math.prod(database.dimensions(edge))
                if count != 1:
                    addresses = (
                        np.arange(count, dtype=np.uint64)[:, None] * int(edge["stride"]) + addresses[None, :]
                    ).reshape(-1)
                    ids = np.tile(ids, count)
                parts.append((addresses + int(edge["offset"]), ids))
            result = (
                (np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts]))
                if parts
                else (np.empty(0, dtype=np.uint64), np.empty(0, dtype=np.uint32))
            )
            if len(result[0]) <= 4096:
                cache[key] = result
            return result

        addresses, ids = expand(database.root_type, ((), (), ()))
        addresses += database.address
        order = np.argsort(addresses, kind="stable")
        self.addresses, self.group_ids = addresses[order], ids[order]
        if len(addresses) > 1 and np.any(self.addresses[1:] == self.addresses[:-1]):
            raise ValueError("Signoff requires unambiguous, non-aliased register addresses")
        widths = np.array([g.width for g in self.groups], dtype=np.uint32)
        self.widths = widths[self.group_ids]
        grouped = np.argsort(self.group_ids, kind="stable")
        boundaries = np.cumsum(np.bincount(self.group_ids, minlength=len(self.groups)))[:-1]
        self.indices = list(np.split(grouped, boundaries)) if self.groups else []
        self.group_offsets = np.empty(
            len(addresses), dtype=np.uint32 if len(addresses) < 2**32 else np.uint64
        )
        for indices in self.indices:
            self.group_offsets[indices] = np.arange(len(indices), dtype=self.group_offsets.dtype)

    def read_many(self, indices: np.ndarray) -> np.ndarray:
        dtype = object if np.any(self.widths[indices] > 8) else np.uint64
        values = np.empty(len(indices), dtype=dtype)
        fast = getattr(self.master, "read_many_numpy", None)
        for first in range(0, len(indices), self.batch_size):
            selected = indices[first : first + self.batch_size]
            addresses, widths = self.addresses[selected], self.widths[selected]
            result = (
                fast(addresses, widths)
                if callable(fast)
                else self.master.read_many(
                    [AccessOp(int(a), width=int(w)) for a, w in zip(addresses, widths, strict=True)]
                )
            )
            if np.shape(result) != (len(selected),):
                raise ValueError("Master read_many returned a different number of results")
            values[first : first + len(selected)] = result
        return values

    def write_many(self, indices: np.ndarray, values: np.ndarray) -> None:
        fast = getattr(self.master, "write_many_numpy", None)
        for first in range(0, len(indices), self.batch_size):
            selected = indices[first : first + self.batch_size]
            addresses, widths = self.addresses[selected], self.widths[selected]
            payload = values[first : first + len(selected)]
            if callable(fast):
                fast(addresses, payload, widths)
            else:
                self.master.write_many(
                    [
                        AccessOp(int(a), int(v), int(w))
                        for a, v, w in zip(addresses, payload, widths, strict=True)
                    ]
                )

    def iter_paths(self) -> Iterator[tuple[str, int]]:
        """Expand register paths only when serializing evidence."""
        for path, address, _ in self._iter_nodes(REGISTER):
            yield path, address

    def iter_memory_paths(self) -> Iterator[tuple[str, int, int]]:
        """One record per memory window, never one per memory word."""
        yield from self._iter_nodes(MEMORY)

    def _iter_nodes(self, wanted: int) -> Iterator[tuple[str, int, int]]:
        database = self.database
        found: dict[int, bool] = {}

        def contains(type_id: int) -> bool:
            # Never expand array instances of subtrees without a wanted node.
            if type_id not in found:
                kind = int(database.types[type_id]["kind"])
                found[type_id] = kind == wanted or (
                    kind not in (REGISTER, FIELD)
                    and any(contains(int(edge["type"])) for edge in database.child_rows(type_id))
                )
            return found[type_id]

        def walk(type_id: int, path: str, address: int) -> Iterator[tuple[str, int, int]]:
            kind = int(database.types[type_id]["kind"])
            if kind == wanted:
                yield path, address, type_id
            if kind == REGISTER:
                return
            if kind == FIELD:
                return
            for edge in database.child_rows(type_id):
                if not contains(int(edge["type"])):
                    continue
                name = f"{path}.{database.strings[int(edge['name'])]}"
                dimensions = database.dimensions(edge)
                child_address = address + int(edge["offset"])
                if dimensions:
                    for linear, indices in enumerate(product(*(range(d) for d in dimensions))):
                        suffix = "".join(f"[{i}]" for i in indices)
                        yield from walk(
                            int(edge["type"]), name + suffix, child_address + linear * int(edge["stride"])
                        )
                else:
                    yield from walk(int(edge["type"]), name, child_address)

        yield from walk(database.root_type, database.name, database.address)


def database_totals(database: RegisterDatabase) -> tuple[int, int]:
    """Independent multiplicity count, not derived from result array lengths."""
    cache: dict[int, tuple[int, int]] = {}

    def count(type_id: int) -> tuple[int, int]:
        if type_id in cache:
            return cache[type_id]
        kind = int(database.types[type_id]["kind"])
        if kind == FIELD:
            return 0, 1
        registers, fields = (1 if kind == REGISTER else 0), 0
        for edge in database.child_rows(type_id):
            r, f = count(int(edge["type"]))
            multiplicity = math.prod(database.dimensions(edge))
            registers += r * multiplicity
            fields += f * multiplicity
        cache[type_id] = registers, fields
        return cache[type_id]

    return count(database.root_type)
