"""Instance-path metadata for generated native modules, computed on demand.

Native classes are shared by every structurally identical instance, so a
generated register or memory carries only its index into a depth-first
numbering of the design's registers and memories (``_rdl_index``). The
generated runtime used to spell out one ``{"name", "path"}`` entry per
index; :class:`InstanceTable` derives the same entries from one small
layout per generated class instead, so the emitted metadata grows with the
number of types rather than the number of instance paths.

A layout is ``(self_indexed, entries)``. ``entries`` lists the children that
contain indexed nodes, in index order, as ``(rdl_name, array_suffix,
index_offset, child_layout)``; ``child_layout`` is ``-1`` for a register.
Memories are self-indexed: their own index precedes their registers'.
Array elements share one index, and their paths keep the RDL ``[]`` suffix.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator, Mapping, Sequence

Layout = tuple[bool, tuple[tuple[str, str, int, int], ...]]

__all__ = ["InstanceTable", "Layout"]


class InstanceTable(Mapping[int, dict[str, str]]):
    """Read-only ``{index: {"name": ..., "path": ...}}`` over a layout tree."""

    def __init__(self, root_name: str, root: int, layouts: Sequence[Layout], count: int) -> None:
        self._root_name = root_name
        self._root = root
        self._layouts = layouts
        self._count = count
        self._offsets: dict[int, list[int]] = {}
        self._cache: dict[int, dict[str, str]] = {}

    def __len__(self) -> int:
        return self._count

    def __iter__(self) -> Iterator[int]:
        return iter(range(self._count))

    def __getitem__(self, index: int) -> dict[str, str]:
        cached = self._cache.get(index)
        if cached is not None:
            return cached
        if not isinstance(index, int) or not 0 <= index < self._count:
            raise KeyError(index)
        remaining, layout, path = index, self._root, self._root_name
        while True:
            entries = self._layouts[layout][1]
            offsets = self._offsets.get(layout)
            if offsets is None:
                offsets = self._offsets[layout] = [entry[2] for entry in entries]
            name, suffix, offset, child = entries[bisect_right(offsets, remaining) - 1]
            remaining -= offset
            path = f"{path}.{name}{suffix}"
            if child < 0 or (remaining == 0 and self._layouts[child][0]):
                entry = self._cache[index] = {"name": name, "path": path}
                return entry
            layout = child
