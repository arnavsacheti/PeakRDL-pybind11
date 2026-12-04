"""Vectorized, strict-SystemRDL policy simulator for self-testing signoff.

Unlike the legacy SimMaster convention, ``wclr``/``wset`` mean any write
clears/sets the entire field. Reserved and non-readable bits read as zero;
RO writes are ignored. This model does not pretend to model hardware events.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

from ..datadriven.database import READ, WRITE, RegisterDatabase
from ..masters.base import AccessOp, MasterBase
from .adapter import GroupSpec, SignoffAdapter


class PolicySimulator(MasterBase):
    """Reset-seeded transport implementing all standard onread/onwrite tokens.

    User-defined effects are not modeled; the suite reports them unchecked.
    Override ``_after_read`` / ``_after_write`` to plant silicon-like faults.
    No per-register model or navigation object is allocated.
    """

    can_peek = True

    def __init__(self, database: RegisterDatabase, *, state: Mapping[int, int] | None = None) -> None:
        self.layout = SignoffAdapter(database, self)
        self.groups = self.layout.groups
        self.values = np.zeros(
            len(self.layout.addresses), dtype=object if np.any(self.layout.widths > 8) else np.uint64
        )
        self.written = np.zeros(len(self.values), dtype=bool)
        self.read_batches = self.write_batches = 0
        for group, indices in zip(self.groups, self.layout.indices, strict=True):
            reset = sum((f.reset or 0) << f.lsb for f in group.fields)
            self.values[indices] = reset
        if state:
            for address, value in state.items():
                index = self._lookup(np.array([address], dtype=np.uint64), None)[0]
                self.values[index] = value

    def _lookup(self, addresses: np.ndarray, widths: np.ndarray | None) -> np.ndarray:
        indices = np.searchsorted(self.layout.addresses, addresses)
        if np.any(indices >= len(self.values)) or np.any(self.layout.addresses[indices] != addresses):
            raise KeyError("Simulator access is not a declared register start")
        if widths is not None and np.any(self.layout.widths[indices] != widths):
            raise ValueError("Simulator access width differs from the RDL register width")
        return indices

    def _after_read(self, group: GroupSpec, current: np.ndarray) -> np.ndarray:
        updated = current.copy()
        for field in group.fields:
            if field.access & READ and field.on_read == "rclr":
                updated &= ((1 << (group.width * 8)) - 1) ^ field.mask
            elif field.access & READ and field.on_read == "rset":
                updated |= field.mask
        return updated

    def _after_write(
        self, group: GroupSpec, current: np.ndarray, payload: np.ndarray, already_written: np.ndarray
    ) -> np.ndarray:
        updated = current.copy()
        full_mask = (1 << (group.width * 8)) - 1
        for field in group.fields:
            if not field.access & WRITE:
                continue
            mask = field.mask
            old, bits = current & mask, payload & mask
            effect = field.on_write
            if effect == "woclr":
                changed = old & (mask ^ bits)
            elif effect == "woset":
                changed = old | bits
            elif effect == "wot":
                changed = old ^ bits
            elif effect == "wzc":
                changed = old & bits
            elif effect == "wzs":
                changed = old | (mask ^ bits)
            elif effect == "wzt":
                changed = old ^ (mask ^ bits)
            elif effect == "wclr":
                changed = np.zeros_like(old)
            elif effect == "wset":
                changed = np.full_like(old, mask)
            else:
                changed = bits
            if field.sw in ("rw1", "w1"):
                changed = np.where(already_written, old, changed)
            if field.singlepulse:
                changed = np.zeros_like(old)
            updated = (updated & (full_mask ^ mask)) | changed
        return updated

    @staticmethod
    def _duplicates(indices: np.ndarray) -> bool:
        return bool(
            len(indices) > 1
            and np.any(indices[1:] <= indices[:-1])
            and len(np.unique(indices)) != len(indices)
        )

    def read_many_numpy(self, addresses: np.ndarray, widths: np.ndarray) -> np.ndarray:
        indices = self._lookup(addresses, widths)
        if self._duplicates(indices):
            return np.array(
                [self.read(int(a), int(w)) for a, w in zip(addresses, widths, strict=True)],
                dtype=self.values.dtype,
            )
        self.read_batches += 1
        result = self.values[indices]
        ids = self.layout.group_ids[indices]
        for group_id in np.unique(ids):
            selected = ids == group_id
            group = self.groups[int(group_id)]
            if any(f.access & READ and f.on_read in ("rclr", "rset") for f in group.fields):
                self.values[indices[selected]] = self._after_read(group, result[selected])
            readable = sum(field.mask for field in group.fields if field.access & READ)
            result[selected] &= readable
        return result

    def write_many_numpy(self, addresses: np.ndarray, values: np.ndarray, widths: np.ndarray) -> None:
        indices = self._lookup(addresses, widths)
        if self._duplicates(indices):
            for a, v, w in zip(addresses, values, widths, strict=True):
                self.write(int(a), int(v), int(w))
            return
        self.write_batches += 1
        ids = self.layout.group_ids[indices]
        for group_id in np.unique(ids):
            selected = ids == group_id
            chosen = indices[selected]
            self.values[chosen] = self._after_write(
                self.groups[int(group_id)], self.values[chosen], values[selected], self.written[chosen]
            )
        self.written[indices] = True

    def read(self, address: int, width: int) -> int:
        return int(self.read_many_numpy(np.array([address], dtype=np.uint64), np.array([width]))[0])

    def write(self, address: int, value: int, width: int) -> None:
        self.write_many_numpy(
            np.array([address], dtype=np.uint64),
            np.array([value], dtype=self.values.dtype),
            np.array([width]),
        )

    def read_many(self, ops: Sequence[AccessOp]) -> list[int]:
        return self.read_many_numpy(
            np.fromiter((op.address for op in ops), dtype=np.uint64, count=len(ops)),
            np.fromiter((op.width for op in ops), dtype=np.uint32, count=len(ops)),
        ).tolist()

    def write_many(self, ops: Sequence[AccessOp]) -> None:
        self.write_many_numpy(
            np.fromiter((op.address for op in ops), dtype=np.uint64, count=len(ops)),
            np.fromiter((op.value for op in ops), dtype=self.values.dtype, count=len(ops)),
            np.fromiter((op.width for op in ops), dtype=np.uint32, count=len(ops)),
        )

    def peek(self, address: int, width: int) -> int:
        index = self._lookup(np.array([address], dtype=np.uint64), np.array([width]))[0]
        group = self.groups[int(self.layout.group_ids[index])]
        return int(self.values[index]) & sum(f.mask for f in group.fields if f.access & READ)
