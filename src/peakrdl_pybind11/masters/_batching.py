"""Ordered burst grouping shared by transport masters."""

from collections.abc import Iterator, Sequence

from .base import AccessOp


def contiguous_runs(ops: Sequence[AccessOp]) -> Iterator[tuple[int, int]]:
    """Yield half-open input slices with adjacent, aligned, equal-width accesses.

    Never sort or deduplicate: repeated addresses and read/write side effects
    must retain their original order. Unaligned operations remain singletons.
    """
    first = 0
    while first < len(ops):
        op = ops[first]
        last = first + 1
        if op.address % op.width == 0:
            while last < len(ops):
                following = ops[last]
                if following.width != op.width or following.address != op.address + (last - first) * op.width:
                    break
                last += 1
        yield first, last
        first = last
