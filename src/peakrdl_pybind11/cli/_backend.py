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


def _scan(top: AddressableNode, limit: int) -> int:
    """Count distinct register paths, saturating at limit + 1.

    Native codegen emits array entries once, so array dimensions do not multiply
    the count; this mirrors what the native build actually pays for. Repeated named
    component types share their subtree result; the traversal never unrolls arrays.
    """
    from systemrdl.node import AddressableNode, RegNode

    cache: dict[str, int] = {}

    def scan(node: AddressableNode) -> int:
        if isinstance(node, RegNode):
            return 1
        identity = node.get_global_type_name()
        hit = cache.get(identity) if identity is not None else None
        if hit is None:
            total = 0
            for child in node.children(unroll=False):
                if isinstance(child, AddressableNode):
                    total += scan(child)
                    if total > limit:
                        break
            hit = min(total, limit + 1)
            if identity is not None:
                cache[identity] = hit
        return hit

    return scan(top)


def select_backend(top: AddressableNode, threshold: int = 5000) -> str:
    """Select by distinct register-path count, independently of memories or host PATH."""
    return "data" if _scan(top, threshold) > threshold else "native"
