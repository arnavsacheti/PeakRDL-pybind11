"""Cheap CLI backend selection, without unrolling register arrays."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from systemrdl.node import AddressableNode


def parse_auto_threshold(value: str) -> int:
    threshold = int(value)
    if threshold < 0:
        raise argparse.ArgumentTypeError("auto threshold must be nonnegative")
    return threshold


def _scan(top: AddressableNode, limit: int) -> tuple[int, bool]:
    """Return (distinct register paths saturating at limit + 1, design contains a ``mem``).

    Native codegen emits array entries once, so array dimensions do not multiply
    the count; this mirrors what the native build actually pays for. Repeated named
    component types share their subtree result; the traversal never unrolls arrays.
    """
    from systemrdl.node import AddressableNode, MemNode, RegNode

    cache: dict[str, tuple[int, bool]] = {}

    def scan(node: AddressableNode) -> tuple[int, bool]:
        if isinstance(node, RegNode):
            return 1, False
        if isinstance(node, MemNode):
            return 0, True
        identity = node.get_global_type_name()
        hit = cache.get(identity) if identity is not None else None
        if hit is None:
            total, has_mem = 0, False
            for child in node.children(unroll=False):
                if isinstance(child, AddressableNode):
                    n, m = scan(child)
                    total += n
                    has_mem = has_mem or m
                    if total > limit and has_mem:
                        break
            hit = (min(total, limit + 1), has_mem)
            if identity is not None:
                cache[identity] = hit
        return hit

    return scan(top)


def select_backend(top: AddressableNode, threshold: int = 5000) -> str:
    """Pick ``data`` only for large designs that use nothing the data backend lacks.

    The data backend has no memory-window I/O, so any design containing a ``mem``
    stays native regardless of size. Selection depends only on the design (never
    on the export host's PATH), so output is reproducible across machines.
    """
    count, has_mem = _scan(top, threshold)
    return "data" if count > threshold and not has_mem else "native"
