"""Cheap CLI backend selection, without unrolling register arrays."""

from __future__ import annotations

import argparse
import math
import os
import shlex
import shutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from systemrdl.node import AddressableNode


def parse_auto_threshold(value: str) -> int:
    threshold = int(value)
    if threshold < 0:
        raise argparse.ArgumentTypeError("auto threshold must be nonnegative")
    return threshold


def _native_toolchain_available() -> bool:
    if shutil.which("cmake") is None:
        return False
    compiler = os.environ.get("CXX")
    if compiler:
        command = shlex.split(compiler)
        return bool(command) and shutil.which(command[0]) is not None
    return any(shutil.which(command) is not None for command in ("c++", "g++", "clang++", "cl"))


def _register_count(top: AddressableNode, limit: int) -> int:
    """Count distinct register paths, saturating at limit + 1.

    Array dimensions multiply counts, not traversal. Repeated named component
    types share their subtree count; instance multiplicity is applied outside
    that cache. The compiler's normal child iterator excludes absent instances.
    """
    from systemrdl.node import AddressableNode, MemNode, RegNode

    counts: dict[str, int] = {}

    def count(node: AddressableNode) -> int:
        if isinstance(node, RegNode):
            subtotal = 1
        elif isinstance(node, MemNode):
            subtotal = 0
        else:
            identity = node.get_global_type_name()
            subtotal = counts.get(identity) if identity is not None else None
            if subtotal is None:
                subtotal = 0
                for child in node.children(unroll=False):
                    if isinstance(child, AddressableNode):
                        subtotal += count(child)
                        if subtotal > limit:
                            subtotal = limit + 1
                            break
                if identity is not None:
                    counts[identity] = subtotal
        return min(limit + 1, subtotal * math.prod(node.array_dimensions or ()))

    return count(top)


def select_backend(top: AddressableNode, threshold: int = 5000) -> str:
    """Prefer data for large instance maps or missing native build executables."""
    if not _native_toolchain_available() or _register_count(top, threshold) > threshold:
        return "data"
    return "native"
