"""Compact, pickle-free SystemRDL database. Arrays are never unrolled at export."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from systemrdl.node import AddressableNode, Node, RootNode

CONTAINER, REGISTER, FIELD, MEMORY = range(4)
READ, WRITE = 1, 2
ON_READ = (None, "rclr", "rset", "ruser")
ON_WRITE = (None, "woset", "woclr", "wot", "wzs", "wzc", "wzt", "wclr", "wset", "wuser")
TYPE_DTYPE = np.dtype(
    [
        ("kind", "u1"),
        ("size", "<u8"),
        ("width", "<u4"),
        ("lsb", "<u4"),
        ("accesswidth", "<u4"),
        ("access", "u1"),
        ("on_read", "u1"),
        ("on_write", "u1"),
        ("first", "<u4"),
        ("count", "<u4"),
    ]
)
EDGE_DTYPE = np.dtype(
    [
        ("type", "<u4"),
        ("name", "<u4"),
        ("offset", "<u8"),
        ("stride", "<u8"),
        ("first_dim", "<u4"),
        ("ndim", "<u2"),
    ]
)


class RegisterDatabase:
    """Type/edge/dimension tables plus a shared string pool, independent of the compiler.

    An edge describes one child declaration, including its entire array. Repeated
    regfile/register layouts share types even when their RDL type names differ.
    Loading and creating a SoC do not expand arrays or construct register objects.
    """

    def __init__(
        self,
        types: np.ndarray,
        edges: np.ndarray,
        dims: np.ndarray,
        metadata: dict,
    ) -> None:
        self.types, self.edges, self.dims = types, edges, dims
        self.metadata = metadata
        self.strings: list[str] = metadata["strings"]
        self.type_metadata: list[dict] = metadata["types"]
        self.root_type: int = metadata["root_type"]
        self.name: str = metadata["name"]
        self.address: int = metadata["address"]
        self._layout: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        self._layout_with_mem: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        for table in (types, edges, dims):
            table.flags.writeable = False

    def dimensions(self, edge: np.void) -> tuple[int, ...]:
        first, count = int(edge["first_dim"]), int(edge["ndim"])
        return tuple(int(d) for d in self.dims[first : first + count])

    def child_rows(self, type_id: int) -> np.ndarray:
        row = self.types[type_id]
        first, count = int(row["first"]), int(row["count"])
        return self.edges[first : first + count]

    @property
    def register_count(self) -> int:
        return self._node_count(REGISTER)

    @property
    def memory_count(self) -> int:
        """Number of memory windows, not their potentially enormous entry count."""
        return self._node_count(MEMORY)

    def _node_count(self, kind: int) -> int:
        counts: dict[int, int] = {}

        def count(type_id: int) -> int:
            if type_id not in counts:
                counts[type_id] = int(self.types[type_id]["kind"] == kind) + sum(
                    count(int(e["type"])) * math.prod(self.dimensions(e)) for e in self.child_rows(type_id)
                )
            return counts[type_id]

        return count(self.root_type)

    @property
    def table_bytes(self) -> int:
        return self.types.nbytes + self.edges.nbytes + self.dims.nbytes

    def save(self, path: str | Path) -> Path:
        """Write one compressed NPZ, containing only primitive arrays and UTF-8 JSON."""
        path = Path(path)
        if path.suffix != ".npz":
            path = path / "registers.npz"
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = json.dumps(self.metadata, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        np.savez_compressed(
            path,
            types=self.types,
            edges=self.edges,
            dims=self.dims,
            metadata=np.frombuffer(metadata, dtype=np.uint8),
        )
        return path

    def register_layout(self, *, include_mem: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Sorted software addresses/byte widths/type IDs, expanded only on demand.

        Memory words are expanded only with explicit ``include_mem=True``. Words
        overlapping declared registers are omitted in favor of the register's
        more specific access/side-effect policy. Default register snapshots never
        allocate space proportional to memory depth.
        """
        existing = self._layout_with_mem if include_mem else self._layout
        if existing is not None:
            return existing
        cache: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}

        def expand(type_id: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
            if type_id in cache:
                return cache[type_id]
            row = self.types[type_id]
            if row["kind"] == REGISTER:
                return (
                    np.zeros(1, dtype=np.uint64),
                    np.array([int(row["width"]) // 8], dtype=np.uint32),
                    np.array([type_id], dtype=np.uint32),
                )
            parts: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
            if include_mem and row["kind"] == MEMORY:
                entries = self.type_metadata[type_id].get("entries")
                if not row["width"] or entries is None:
                    raise ValueError("Legacy database lacks memory geometry/access policy; re-export the RDL")
                parts.append(
                    (
                        np.arange(entries, dtype=np.uint64) * (int(row["size"]) // entries),
                        np.full(entries, (int(row["width"]) + 7) // 8, dtype=np.uint32),
                        np.full(entries, type_id, dtype=np.uint32),
                    )
                )
            for edge in self.child_rows(type_id):
                addr, widths, ids = expand(int(edge["type"]))
                if not len(addr):
                    continue
                n = math.prod(self.dimensions(edge))
                if n != 1:
                    addr = (
                        np.arange(n, dtype=np.uint64)[:, None] * int(edge["stride"]) + addr[None, :]
                    ).reshape(-1)
                    widths, ids = np.tile(widths, n), np.tile(ids, n)
                parts.append((addr + int(edge["offset"]), widths, ids))
            if parts:
                result = (
                    np.concatenate([part[0] for part in parts]),
                    np.concatenate([part[1] for part in parts]),
                    np.concatenate([part[2] for part in parts]),
                )
            else:
                result = (
                    np.empty(0, dtype=np.uint64),
                    np.empty(0, dtype=np.uint32),
                    np.empty(0, dtype=np.uint32),
                )
            if len(result[0]) <= 4096:
                cache[type_id] = result
            return result

        addresses, widths, ids = expand(self.root_type)
        addresses += self.address
        order = np.argsort(addresses, kind="stable")
        addresses, widths, ids = addresses[order], widths[order], ids[order]
        if include_mem:
            reg_addresses, reg_widths, _ = self.register_layout()
            if len(reg_addresses):
                previous = np.searchsorted(reg_addresses, addresses + widths - 1, side="right") - 1
                valid = previous >= 0
                overlaps = valid & (reg_addresses[previous] + reg_widths[previous] > addresses)
                keep = (self.types["kind"][ids] != MEMORY) | ~overlaps
                addresses, widths, ids = addresses[keep], widths[keep], ids[keep]
            self._layout_with_mem = addresses, widths, ids
            return self._layout_with_mem
        self._layout = addresses, widths, ids
        return self._layout


def load_database(path: str | Path) -> RegisterDatabase:
    """Read a database file or an export directory; never execute generated code."""
    path = Path(path)
    if path.is_dir():
        path /= "registers.npz"
    with np.load(path, allow_pickle=False) as data:
        metadata = json.loads(data["metadata"].tobytes())
        if metadata.get("version") != 1:
            raise ValueError("Unsupported data-driven register database version")
        return RegisterDatabase(data["types"], data["edges"], data["dims"], metadata)


def build_database(root: RootNode | AddressableNode) -> RegisterDatabase:
    """Deduplicate an elaborated tree without visiting array elements.

    Compiler-normalized global type names include lexical parameters and (by
    default) dynamic property overrides, but not placement: a field's bit
    position and reset belong to its instance, and the compiler lays out other
    types' contents using the enclosing addrmap's bit order, addressing mode
    and alignment. Containers and registers are cached by name and that context
    before walking children. Memories and fields use the structural key, which
    also merges equivalent independent definitions.
    """
    from systemrdl.node import (
        AddressableNode,
        AddrmapNode,
        FieldNode,
        MemNode,
        RegfileNode,
        RegNode,
        RootNode,
    )
    from systemrdl.source_ref import FileSourceRef

    top = root.top if isinstance(root, RootNode) else root
    # RDLCompiler(extended_dpa_type_names=False) omits dynamic property
    # assignments from type names, which then no longer identify layouts.
    names_identify_types = top.env.use_extended_type_name_gen
    types: list[tuple] = []
    edges: list[tuple] = []
    dims: list[int] = []
    strings: list[str] = []
    string_ids: dict[str, int] = {}
    metadata: list[dict] = []
    structural: dict[tuple, int] = {}
    shared: dict[tuple, int] = {}
    source_paths: set[str] = set()

    def intern(text: str) -> int:
        if text not in string_ids:
            string_ids[text] = len(strings)
            strings.append(text)
        return string_ids[text]

    def visit(node: Node, placement: tuple) -> int:
        refs = (node.inst.inst_src_ref, node.inst.def_src_ref, *node.inst.property_src_ref.values())
        for ref in refs:
            if isinstance(ref, FileSourceRef) and ref.path:
                source_paths.add(ref.path)
        by_name = not isinstance(node, (FieldNode, MemNode))
        name = node.get_global_type_name() if by_name and names_identify_types else None
        identity = None if name is None else (name, placement)
        if identity is not None:
            cached = shared.get(identity)
            if cached is not None:
                return cached
        kind, size, width, lsb, accesswidth, access, on_read, on_write = CONTAINER, 0, 0, 0, 0, 0, 0, 0
        extra: dict = {"description": node.get_property("desc")}
        annotations = {
            name: node.get_property(name)
            for name in ("power_domain", "security_domain", "signoff_skip")
            if name in node.list_properties()
        }
        if annotations:
            extra["signoff"] = annotations
        if isinstance(node, FieldNode):
            kind, width, lsb = FIELD, node.width, node.low
            access = (READ if node.is_sw_readable else 0) | (WRITE if node.is_sw_writable else 0)
            effect = node.get_property("onread")
            on_read = ON_READ.index(effect.name if effect is not None else None)
            effect = node.get_property("onwrite")
            on_write = ON_WRITE.index(effect.name if effect is not None else None)
            reset = node.get_property("reset")
            extra["reset"] = reset if isinstance(reset, int) else None
            if node.get_property("singlepulse"):
                extra["singlepulse"] = True
            if any(node.get_property(prop) for prop in ("hwclr", "hwset", "sticky", "stickybit", "counter")):
                extra["is_volatile"] = True
            encode = node.get_property("encode")
            if encode is not None:
                extra["encode"] = {name: int(member) for name, member in encode.__members__.items()}
                extra["enum_name"] = encode.__name__
            extra["sw"] = node.get_property("sw").name
        elif isinstance(node, RegNode):
            kind, width, size = REGISTER, node.get_property("regwidth"), node.size
            accesswidth = node.get_property("accesswidth")
        elif isinstance(node, MemNode):
            kind, width, size = MEMORY, node.get_property("memwidth"), node.size
            access = (READ if node.is_sw_readable else 0) | (WRITE if node.is_sw_writable else 0)
            extra["entries"] = node.get_property("mementries")
            extra["sw"] = node.get_property("sw").name
        elif isinstance(node, AddressableNode):
            kind, size = CONTAINER, node.size
        else:
            raise TypeError(f"Unsupported database node: {type(node).__name__}")
        meta_key = json.dumps(extra, sort_keys=True, separators=(",", ":"))
        attributes = kind, size, width, lsb, accesswidth, access, on_read, on_write
        # Normalized types hit above, before property/size inspection. Besides
        # avoiding duplicate work, this avoids allocating temporary Node overlays
        # for every copied container's size on very large elaborated trees.
        # Imported trees without type identities still use structural dedup.
        # Memories and fields are visited once per parent layout: key only.
        shared_key = None
        if by_name:
            shared_key = identity if identity is not None else (id(node.inst.children), attributes, meta_key)
            if shared_key in shared:
                return shared[shared_key]
        # Mirror the compiler's placement stacks for the children: addrmaps set
        # all three, and a regfile may override the inherited alignment.
        if isinstance(node, AddrmapNode):
            placement = (
                node.get_property("msb0"),
                node.get_property("addressing"),
                node.get_property("alignment"),
            )
        elif isinstance(node, RegfileNode) and node.get_property("alignment") is not None:
            placement = (*placement[:2], node.get_property("alignment"))
        child_specs = []
        for child in node.children(unroll=False):
            if not isinstance(child, (AddressableNode, FieldNode)):
                continue  # Signals have no software address or access API.
            child_type = visit(child, placement)
            is_addressable = isinstance(child, AddressableNode)
            dimensions = tuple(child.array_dimensions or ()) if is_addressable else ()
            child_specs.append(
                (
                    child_type,
                    intern(child.inst_name),
                    child.raw_address_offset if is_addressable else 0,
                    (child.array_stride or 0) if is_addressable else 0,
                    dimensions,
                )
            )
        key = attributes, meta_key, tuple(child_specs)
        if key not in structural:
            type_id = len(types)
            structural[key] = type_id
            first = len(edges)
            for child_type, name, offset, stride, dimensions in child_specs:
                edges.append((child_type, name, offset, stride, len(dims), len(dimensions)))
                dims.extend(dimensions)
            types.append((*attributes, first, len(child_specs)))
            metadata.append(extra)
        if shared_key is not None:
            shared[shared_key] = structural[key]
        return structural[key]

    # Unknown context outside the visited subtree: consistent, never a false hit.
    root_type = visit(top, (None, None, None))
    sources = {}
    for filename in sorted(source_paths):
        path = Path(filename).resolve()
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    digest.update(chunk)
            sources[str(path)] = digest.hexdigest()
    return RegisterDatabase(
        np.array(types, dtype=TYPE_DTYPE),
        np.array(edges, dtype=EDGE_DTYPE),
        np.array(dims, dtype=np.uint64),
        {
            "version": 1,
            "root_type": root_type,
            "name": top.inst_name,
            "address": top.absolute_address,
            "strings": strings,
            "types": metadata,
            "sources": sources,
        },
    )


def export_datadriven(
    root: RootNode | AddressableNode,
    out_dir: str | Path,
    *,
    soc_name: str | None = None,
    gen_pyi: bool = True,
) -> Path:
    """Export a build-free register database; return its NPZ path.

    With ``gen_pyi`` (the default) the typed loader module ``<soc_name>.py`` and
    its ``.pyi`` stub are written beside the database; ``soc_name`` defaults to
    the root node's name (see :func:`~peakrdl_pybind11.datadriven.write_typed_module`).
    Without it, a loader an earlier export wrote there is removed.
    """
    from .stubs import _remove_typed_module, write_typed_module

    database = build_database(root)
    path = database.save(out_dir)
    if gen_pyi:
        write_typed_module(database, path, soc_name=soc_name)
    else:
        _remove_typed_module(database, path, soc_name)
    return path
