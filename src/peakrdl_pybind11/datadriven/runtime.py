"""Lazy, cached navigation and policy-aware I/O over compact register tables."""

from __future__ import annotations

import math
import operator
from collections.abc import Iterator, Sequence
from enum import IntEnum
from pathlib import Path
from types import EllipsisType
from typing import Literal, NamedTuple, SupportsIndex, cast, overload

import numpy as np
import numpy.typing as npt

from .._rmw import NEUTRAL_ONE, NO_NEUTRAL, rmw_payload
from ..masters.base import AccessOp, MasterBase
from ..runtime.errors import AccessError, NotSupportedError, SideEffectError
from ..runtime.info import ArrayInfo
from ..runtime.routing import _attribute_child, resolve_path
from ..runtime.side_effects import check_read_allowed
from ..runtime.values import FieldValue, RegisterValue, _field_range_error
from .database import (
    CONTAINER,
    FIELD,
    MEMORY,
    ON_READ,
    ON_WRITE,
    READ,
    REGISTER,
    WRITE,
    RegisterDatabase,
    load_database,
)

# Accesses per master read_many/write_many call in bulk I/O.
_BATCH = 65536
_KIND_NAMES = {CONTAINER: "container", REGISTER: "register", FIELD: "field", MEMORY: "memory"}
# walk(kind=...) tokens and the node kind each selects ("array" selects NodeArray views).
_WALK_KINDS = {"array": -1, "reg": REGISTER, "field": FIELD, "mem": MEMORY}


class _Type:
    """Runtime metadata is built once per accessed layout, not per instance."""

    def __init__(self, context: _Context, type_id: int) -> None:
        self.id = type_id
        self.row = context.database.types[type_id]
        self.kind = int(self.row["kind"])
        self.width = int(self.row["width"])
        self.lsb = int(self.row["lsb"])
        self.access = int(self.row["access"])
        self.on_read = ON_READ[int(self.row["on_read"])]
        self.on_write = ON_WRITE[int(self.row["on_write"])]
        self.metadata = context.database.type_metadata[type_id]
        self.description = self.metadata["description"]
        self.encode = (
            IntEnum(self.metadata["enum_name"], self.metadata["encode"])
            if "encode" in self.metadata
            else None
        )
        self.children: dict[str, np.void] | None = None
        # Array-view projections onto each member: its step and the axes it adds.
        self.members: dict[str, tuple[_Hop, tuple[tuple[int, int], ...]]] = {}
        self.fields: dict[str, _Type] = {}
        self.field_meta: dict[str, dict] = {}
        self.normal_mask = self.write_only_mask = self.zero_neutral = self.unneutral = 0
        self.side_effect_mask = self.writable_mask = 0
        # A field's bits in its register; a register's (or memory word's) full width.
        self.mask = ((1 << self.width) - 1) << self.lsb
        # Register words in NumPy: unsigned at the register width (a power of two
        # bytes), object above 64 bits. Only register layouts use it.
        self.dtype = np.dtype(object)
        if self.kind == REGISTER:
            if self.width <= 64:
                self.dtype = np.dtype(f"u{self.width // 8}")
            for name, edge in self._index_children(context).items():
                field = context.type(int(edge["type"]))
                self.fields[name] = field
                self.field_meta[name] = {
                    "lsb": field.lsb,
                    "width": field.width,
                    "encode": field.encode,
                    "description": field.description,
                }
                self.access |= field.access
                if field.on_read:
                    self.on_read = field.on_read
                if not field.access & WRITE:
                    continue
                mask = field.mask
                self.writable_mask |= mask
                if field.on_write is None:
                    self.normal_mask |= mask
                    if not field.access & READ:
                        self.write_only_mask |= mask
                    continue
                self.side_effect_mask |= mask  # Never written back as read.
                if field.on_write in NEUTRAL_ONE:
                    self.zero_neutral |= mask  # Write ones to leave these fields alone.
                elif field.on_write in NO_NEUTRAL:
                    self.unneutral |= mask

    def _index_children(self, context: _Context) -> dict[str, np.void]:
        children = self.children
        if children is None:
            db = context.database
            children = {db.strings[int(e["name"])]: e for e in db.child_rows(self.id)}
            self.children = children
        return children

    def child(self, context: _Context, name: str) -> np.void:
        children = self._index_children(context)
        try:
            return children[name]
        except KeyError:
            raise AttributeError(name) from None

    def writable_field(self, path: str, name: str) -> _Type:
        """The named software-writable field of this register, or the error ``modify()`` raises."""
        field = self.fields.get(name)
        if field is None:
            raise AttributeError(f"Unknown field {name!r} on {path}")
        if not field.access & WRITE:
            raise AccessError(f"{path}.{name}", field.metadata["sw"])
        return field

    def rmw_read(self, path: str, mask: int, readable: bool) -> bool:
        """Apply the read-modify-write hazard guards for writing ``mask``; return whether to read first.

        Untouched special-write fields need a neutral value and untouched
        write-only fields cannot be preserved. The read is skipped when every
        bit is named or has a write side effect. A destructive read is refused
        when it would carry over fields software owns; read-only and
        undescribed bits are then written as zero.
        """
        if self.unneutral & ~mask:
            raise SideEffectError(path, "Untouched write-side-effect fields have no neutral write value")
        preserve = self.normal_mask & ~mask
        if preserve & self.write_only_mask:
            raise AccessError(path, "w", "Cannot preserve untouched write-only fields; use write()")
        if not self.mask & ~(mask | self.side_effect_mask):
            return False  # Nothing to carry over as read.
        if self.on_read:
            if preserve:
                raise SideEffectError(path, "Implicit read-modify-write would trigger a read side effect")
            return False
        return readable


class _Context:
    def __init__(self, database: RegisterDatabase, master: MasterBase | None) -> None:
        self.database, self.master = database, master
        self.types: dict[int, _Type] = {}
        self._has: dict[tuple[int, str], bool] = {}

    def type(self, type_id: int) -> _Type:
        if type_id not in self.types:
            self.types[type_id] = _Type(self, type_id)
        return self.types[type_id]

    def has(self, type_id: int, kind: str) -> bool:
        """Whether this type is, or holds below it, a ``walk(kind=...)`` match.

        ``"array"`` asks for an arrayed member anywhere below. Answers are per
        type, so walks skip subtrees (and array elements) that cannot match.
        """
        key = (type_id, kind)
        found = self._has.get(key)
        if found is None:
            db = self.database
            found = int(db.types[type_id]["kind"]) == _WALK_KINDS[kind] or any(
                (kind == "array" and bool(edge["ndim"])) or self.has(int(edge["type"]), kind)
                for edge in db.child_rows(type_id)
            )
            self._has[key] = found
        return found

    def require_master(self) -> MasterBase:
        if self.master is None:
            raise RuntimeError("No master attached; pass master= to load/create or call attach_master()")
        return self.master


class Node:
    """A lazy hierarchy proxy. Attribute navigation caches only requested children.

    Item navigation (``node['read']``) also supports RDL names colliding with API
    methods. ``walk()`` deliberately does not populate navigation caches.
    """

    def __init__(
        self,
        context: _Context,
        type_id: int,
        name: str,
        address: int,
        path: str,
        parent: Node | None = None,
    ) -> None:
        self._context = context
        self._type = context.type(type_id)
        self.name, self.address, self.path, self.parent = name, address, path, parent
        self.description = self._type.description
        self._child_cache: dict[str, Node | NodeArray] = {}

    @property
    def database(self) -> RegisterDatabase:
        return self._context.database

    @property
    def master(self) -> MasterBase | None:
        return self._context.master

    def attach_master(self, master: MasterBase) -> None:
        attach = getattr(master, "attach_soc", None)
        if attach is not None:
            attach(self)
        self._context.master = master

    def _child(self, name: str, edge: np.void, *, cache: bool = True) -> Node | NodeArray:
        if name in self._child_cache:
            return self._child_cache[name]
        address = self.address + int(edge["offset"])
        path = f"{self.path}.{name}"
        if edge["ndim"]:
            child = NodeArray(self._context, edge, name, address, path, self)
        else:
            child = _make_node(self._context, int(edge["type"]), name, address, path, self)
        if cache:
            self._child_cache[name] = child
            # Regular attribute lookup is the hot path after the first access.
            if not hasattr(type(self), name) and name not in self.__dict__:
                self.__dict__[name] = child
        return child

    def __getattr__(self, name: str) -> Node | NodeArray:
        return self._child(name, self._type.child(self._context, name))

    def __getitem__(self, name: str, /) -> Node | NodeArray:
        """A child by name, or a node by path (``soc["blk.regs[3].ctrl"]``).

        Names are looked up as RDL children, so ones colliding with API
        methods (``reg["read"]``) still resolve.
        """
        return resolve_path(self, name, _item_child)

    def __iter__(self) -> Iterator[Node | NodeArray | int]:
        return self._iter_children()

    def _iter_children(self) -> Iterator[Node | NodeArray]:
        db = self.database
        for edge in db.child_rows(self._type.id):
            yield self._child(db.strings[int(edge["name"])], edge, cache=False)

    @overload
    def walk(
        self,
        *,
        kind: Literal["array"],
        include_fields: bool = ...,
        include_containers: bool = ...,
        include_mem: bool = ...,
    ) -> Iterator[NodeArray]: ...

    @overload
    def walk(
        self,
        *,
        kind: Literal["reg", "field", "mem"] | None = ...,
        include_fields: bool = ...,
        include_containers: bool = ...,
        include_mem: bool = ...,
    ) -> Iterator[Node]: ...

    def walk(
        self,
        *,
        kind: str | None = None,
        include_fields: bool = False,
        include_containers: bool = False,
        include_mem: bool = True,
    ) -> Iterator[Node | NodeArray]:
        """Depth-first registers and memory windows; never enumerate memory words.

        Walking a million elements does not retain a million proxies. Array
        elements are visited in SystemRDL row-major order, with the last index
        varying fastest.

        ``kind`` selects one node kind instead: ``"reg"``, ``"field"``,
        ``"mem"``, or ``"array"`` for one :class:`NodeArray` per array instance
        (elements are then only visited to reach arrays nested inside them).
        Subtrees that cannot hold a match are skipped without expanding them.
        """
        if kind is None:
            return self._walk(include_fields, include_containers, include_mem)
        return self._walk_kind(_walk_token(kind))

    def _walk(self, include_fields: bool, include_containers: bool, include_mem: bool) -> Iterator[Node]:
        if isinstance(self, Register):
            yield self
            if not include_fields:
                return
        elif isinstance(self, Field):
            if include_fields:
                yield self
            return
        elif isinstance(self, Memory):
            if include_mem:
                yield self
        elif include_containers:
            yield self
        for child in self._iter_children():
            yield from child._walk(include_fields, include_containers, include_mem)

    def _walk_kind(self, kind: str) -> Iterator[Node | NodeArray]:
        if self._type.kind == _WALK_KINDS[kind]:
            yield self
        db, context = self.database, self._context
        for edge in db.child_rows(self._type.id):
            if (kind == "array" and edge["ndim"]) or context.has(int(edge["type"]), kind):
                yield from self._child(db.strings[int(edge["name"])], edge, cache=False)._walk_kind(kind)

    def find(self, address: int) -> Register | Memory | None:
        """Find a containing register or memory window without expanding arrays."""
        address = operator.index(address)
        if isinstance(self, Register):
            return self if self.address <= address < self.address + self.width // 8 else None
        if not self.address <= address < self.address + int(self._type.row["size"]):
            return None
        fallback = self if isinstance(self, Memory) else None
        db = self.database
        rows = db.child_rows(self._type.id)
        relative = address - self.address
        i = int(np.searchsorted(rows["offset"], relative, side="right")) - 1
        if i < 0:
            return fallback
        edge = rows[i]
        offset = relative - int(edge["offset"])
        kind = int(db.types[int(edge["type"])]["kind"])
        if kind == FIELD:
            return fallback
        dimensions = db.dimensions(edge)
        name = db.strings[int(edge["name"])]
        if dimensions:
            index, inside = divmod(offset, int(edge["stride"]))
            if index >= math.prod(dimensions) or inside >= int(db.types[int(edge["type"])]["size"]):
                return fallback
            array = cast(NodeArray, self._child(name, edge))
            indices = tuple(int(i) for i in np.unravel_index(index, dimensions))
            # All dimensions are supplied, so this is an element, not a subarray.
            child = cast(Node, array[indices])
        else:
            if offset >= int(db.types[int(edge["type"])]["size"]):
                return fallback
            child = cast(Node, self._child(name, edge))
        found = child.find(address)
        return fallback if found is None else found

    def _bulk_indices(
        self,
        addresses: np.ndarray,
        write: bool,
        *,
        include_mem: bool = False,
    ) -> tuple[np.ndarray, np.ndarray]:
        layout, widths, ids = self.database.register_layout(include_mem=include_mem)
        indices = np.searchsorted(layout, addresses)
        if np.any(indices >= len(layout)) or np.any(layout[indices] != addresses):
            raise KeyError("Bulk I/O requires declared register or included memory-word start addresses")
        selected = ids[indices]
        required = WRITE if write else READ
        for type_id in np.unique(selected):
            descriptor = self._context.type(int(type_id))
            if not descriptor.access & required:
                raise AccessError(self.path, "r" if write else "w")
            if not write and descriptor.on_read:
                check_read_allowed(_ReadGuard(self.path, descriptor.on_read))
        return widths[indices], selected

    def read_many(
        self,
        addresses: Sequence[int] | np.ndarray,
        *,
        batch_size: int = 65536,
        include_mem: bool = False,
    ) -> np.ndarray:
        """Policy-checked vector I/O using the existing master's read_many contract.

        Addresses must be declared register starts, or memory-word starts with
        ``include_mem=True``. Reads retain input shape/order; hardware read side
        effects occur just as for individual reads.
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        addresses = _addresses(addresses)
        flat = addresses.reshape(-1)
        widths, _ = self._bulk_indices(flat, False, include_mem=include_mem)
        result = np.empty(len(flat), dtype=object if np.any(widths > 8) else np.uint64)
        master = self._context.require_master()
        for first in range(0, len(flat), batch_size):
            last = first + batch_size
            ops = [
                AccessOp(int(a), width=int(w))
                for a, w in zip(flat[first:last], widths[first:last], strict=True)
            ]
            result[first:last] = master.read_many(ops)
        return result.reshape(addresses.shape)

    def write_many(
        self,
        addresses: Sequence[int] | np.ndarray,
        values: Sequence[int] | np.ndarray,
        *,
        batch_size: int = 65536,
        include_mem: bool = False,
    ) -> None:
        """Raw register writes in transport batches, with the same policy as write()."""
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        addresses = _addresses(addresses)
        values = np.asarray(values)
        if values.shape != addresses.shape:
            raise ValueError("addresses and values must have the same shape")
        flat, values = addresses.reshape(-1), values.reshape(-1)
        widths, _ = self._bulk_indices(flat, True, include_mem=include_mem)
        master = self._context.require_master()
        for first in range(0, len(flat), batch_size):
            last = first + batch_size
            ops = [
                AccessOp(int(a), int(v) & ((1 << (int(w) * 8)) - 1), int(w))
                for a, v, w in zip(flat[first:last], values[first:last], widths[first:last], strict=True)
            ]
            master.write_many(ops)

    def snapshot(self, *, batch_size: int = 65536, include_mem: bool = False) -> np.ndarray:
        """Readable values in address order; memory contents require explicit opt-in.

        Write-only nodes are omitted. Declared registers within memories remain
        included by default; untyped memory words are never implicitly dumped.
        """
        return self.read_many(
            self.snapshot_addresses(include_mem=include_mem),
            batch_size=batch_size,
            include_mem=include_mem,
        )

    def snapshot_addresses(self, *, include_mem: bool = False) -> np.ndarray:
        addresses, _, ids = self.database.register_layout(include_mem=include_mem)
        readable = np.array(
            [bool(self._context.type(int(i)).access & READ) for i in range(len(self.database.types))]
        )
        selected = readable[ids]
        if self.parent is not None:
            size = int(self._type.row["size"])
            selected &= (addresses >= self.address) & (addresses < self.address + size)
        return addresses[selected]

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.path} @ {self.address:#x}>"


_Key = SupportsIndex | slice | EllipsisType
_Selection = tuple[int | range, ...]


class _Hop(NamedTuple):
    """A member step of a projected view: ``blk.regs`` takes ``regs`` of every ``blk`` element."""

    name: str
    ndim: int
    offset: int
    descriptor: _Type


class NodeArray:
    """A lazy, NumPy-style view of an RDL array.

    ``arr[i][j]`` and ``arr[i, j]`` return the element. Slices (negative
    steps included), ``...`` and partial index tuples return another view.
    A view records one ``range`` per axis, so slicing a million-element array
    is O(1) and creates no element objects; bulk I/O computes the element
    addresses (base + index * stride) with NumPy.

    Attribute access projects every element onto a member: ``blk.r10`` views
    register ``r10`` of each ``blk`` element and ``blk.r10.enable`` its field.
    A member that is an array itself adds its axes: ``blk.regs`` has shape
    ``blk.shape + regs.shape``. ``arr["name"]`` reaches members whose names
    collide with this API.

    Register views ``read()``, ``write()`` and ``modify()`` with the access
    policy, read-modify-write rule and side-effect guards of a scalar
    :class:`Register`, batched through the master's ``read_many`` /
    ``write_many`` (``read_many_numpy`` / ``write_many_numpy`` when the master
    has them). Field views ``read()`` and ``write()``.
    """

    __slots__ = (
        "_axes",
        "_base",
        "_cache",
        "_context",
        "_edge",
        "_hops",
        "_line",
        "_name",
        "_path",
        "_projections",
        "_root",
        "_rows",
        "_select",
        "_type",
        "address",
        "parent",
        "shape",
    )

    _context: _Context
    _edge: np.void  # The array declaration.
    _root: NodeArray  # The whole declared array; it owns the element cache.
    _axes: tuple[tuple[int, int], ...]  # (dimension, byte stride) of every axis, fixed ones included.
    _select: _Selection  # Per axis: a fixed index, or the selected indices.
    _hops: tuple[_Hop, ...]
    _type: _Type  # Element layout.
    _base: int  # Address of the element at index 0 on every axis.
    _cache: dict[int, Node]  # Declared elements by row-major index.
    # Row-major indices of a 1-D view without member steps: ``view[i]`` is a cache lookup.
    _line: range | None
    _rows: dict[int, NodeArray] | None  # Integer-indexed rows of a declared multi-dim array.
    _projections: dict[str, NodeArray]
    _name: str | None  # Rendered on first use: most views only do I/O.
    _path: str | None
    address: int  # Address of the first selected element.
    parent: Node  # The node declaring the array.
    shape: tuple[int, ...]

    def __init__(
        self,
        context: _Context,
        edge: np.void,
        name: str,
        address: int,
        path: str,
        parent: Node,
    ) -> None:
        dims = context.database.dimensions(edge)
        self._context, self._edge, self._root = context, edge, self
        self._axes = _row_major(dims, int(edge["stride"]))
        self._select = tuple(range(dim) for dim in dims)
        self._hops = ()
        self._type = context.type(int(edge["type"]))
        self._base = address
        self._cache = {}
        self._line = range(dims[0]) if len(dims) == 1 else None
        self._rows = None if len(dims) == 1 else {}
        self._projections = {}
        self._name, self._path, self.address, self.parent, self.shape = name, path, address, parent, dims

    def _view(
        self,
        select: _Selection,
        hops: tuple[_Hop, ...] | None = None,
        axes: tuple[tuple[int, int], ...] | None = None,
    ) -> NodeArray:
        """Another selection of the same declaration, optionally through more member steps."""
        root = self._root
        view = object.__new__(NodeArray)
        view._context, view._edge, view._root = self._context, self._edge, root
        view._axes = self._axes if axes is None else axes
        view._select = select
        view._hops = self._hops if hops is None else hops
        view._type = view._hops[-1].descriptor if view._hops else root._type
        view._base = root._base + sum(hop.offset for hop in view._hops)
        view._cache = root._cache
        view._line = view._rows = None
        view._projections = {}
        view.parent = root.parent
        view.shape = tuple(len(s) for s in select if isinstance(s, range))
        view._name = view._path = None
        view.address = view._base + sum(
            (s if isinstance(s, int) else s.start) * stride
            for (_, stride), s in zip(view._axes, select, strict=True)
        )
        if len(view.shape) == 1 and not view._hops:
            inner, flat, step, size = view._axes[-1][1], 0, range(0), 1
            for (_, stride), s in zip(view._axes, select, strict=True):
                if isinstance(s, int):
                    flat += s * (stride // inner)
                else:
                    step, size = s, stride // inner
            view._line = range(flat + step.start * size, flat + step.stop * size, step.step * size)
        return view

    @property
    def path(self) -> str:
        """Dotted path; each array level's selection follows its name, as in ``top.blk[1:3].regs[:, 0]``."""
        if self._path is None:
            self._path, self._name = self._label()
        return self._path

    @property
    def name(self) -> str:
        """The last path segment, selection included (``regs[:, 0]``)."""
        if self._name is None:
            self._path, self._name = self._label()
        return self._name

    def _label(self) -> tuple[str, str]:
        root = self._root
        k = len(root._axes)
        suffix = _selection_text(self._select[:k], self._axes[:k])
        path, name = root.path + suffix, root.name + suffix
        for hop in self._hops:
            name = hop.name + _selection_text(self._select[k : k + hop.ndim], self._axes[k : k + hop.ndim])
            path = f"{path}.{name}"
            k += hop.ndim
        return path, name

    def __len__(self) -> int:
        return self.shape[0]

    @property
    def info(self) -> ArrayInfo:
        """Shape, per-axis byte strides (negative for reversed slices), path and first address."""
        return ArrayInfo(
            name=self.name,
            path=self.path,
            address=self.address,
            shape=self.shape,
            strides=self._strides(),
            kind="array",
        )

    @property
    def stride(self) -> int:
        """Byte stride between consecutive elements along the last axis."""
        return self._strides()[-1]

    def _strides(self) -> tuple[int, ...]:
        return tuple(
            stride * s.step
            for (_, stride), s in zip(self._axes, self._select, strict=True)
            if isinstance(s, range)
        )

    @overload
    def __getitem__(self, key: str, /) -> NodeArray: ...

    @overload
    def __getitem__(self, key: slice | EllipsisType, /) -> NodeArray: ...

    @overload
    def __getitem__(self, key: SupportsIndex | tuple[_Key, ...], /) -> Node | NodeArray: ...

    def __getitem__(self, key: str | _Key | tuple[_Key, ...], /) -> Node | NodeArray:
        if type(key) is int:  # The hot path.
            return self._element(key)
        if isinstance(key, str):
            return self._project(key)
        if isinstance(key, (tuple, slice, EllipsisType)):
            return self._index(key if isinstance(key, tuple) else (key,), cache=True)
        return self._element(key)

    def __setitem__(self, key: str | _Key | tuple[_Key, ...], value: npt.ArrayLike, /) -> None:
        target = self[key]
        if isinstance(target, NodeArray):
            target.write(value)
        elif isinstance(target, (Register, Field)):
            target.write(cast(int, value))
        else:
            raise AttributeError(
                f"{target.path} is a {_KIND_NAMES[target._type.kind]}; it cannot be assigned"
            )

    def __getattr__(self, name: str) -> NodeArray:
        if name.startswith("_"):
            raise AttributeError(name)
        return self._project(name)

    def __iter__(self) -> Iterator[Node | NodeArray]:
        for index in range(len(self)):
            yield self._element(index, cache=False)

    def __contains__(self, item: object) -> bool:
        """``i in arr`` tests an axis-0 index; ``node in arr`` whether the node is an element."""
        if isinstance(item, Node):
            return self._holds(item)
        if isinstance(item, (int, np.integer)):
            return 0 <= int(item) < len(self)
        return False

    def _holds(self, node: Node) -> bool:
        if node._type is not self._type or node._context is not self._context:
            return False
        offset, index = node.address - self._base, []
        for (_, stride), selected in zip(self._axes, self._select, strict=True):
            position, offset = divmod(offset, stride)
            if position != selected if isinstance(selected, int) else position not in selected:
                return False
            index.append(position)
        return offset == 0 and self._resolve(tuple(index), False).path == node.path

    def _element(self, index: SupportsIndex, *, cache: bool = True) -> Node | NodeArray:
        """``self[index]`` for one integer: the element of a 1-D view, else a view of the rest."""
        line = self._line
        if line is not None:
            try:
                flat = line[index]
            except IndexError:
                raise IndexError(f"index {index} is out of bounds for axis 0 with size {len(line)}") from None
            except TypeError:
                raise TypeError(_index_type_error(index)) from None
            root = self._root
            element = root._cache.get(flat)
            return element if element is not None else root._flat_element(flat, cache)
        rows = self._rows
        if rows is None:
            return self._index((index,), cache)
        try:
            position = operator.index(index)
        except TypeError:
            raise TypeError(_index_type_error(index)) from None
        dim = self.shape[0]
        if not -dim <= position < dim:
            raise IndexError(f"index {position} is out of bounds for axis 0 with size {dim}")
        position %= dim
        row = rows.get(position)
        if row is None:
            # A declared row is cached like an element, and caches its own rows.
            row = cast(NodeArray, self._index((position,), cache))
            if len(row.shape) > 1:
                row._rows = {}
            if cache:
                rows[position] = row
        return row

    def _index(self, parts: tuple[object, ...], cache: bool) -> Node | NodeArray:
        select = self._apply(parts)
        if any(isinstance(s, range) for s in select):
            return self._view(select)
        return self._resolve(cast(tuple[int, ...], select), cache)

    def _apply(self, parts: tuple[object, ...]) -> _Selection:
        """Compose a NumPy-style index (integers, slices, one ``...``) with this view's selection."""
        free = [axis for axis, s in enumerate(self._select) if isinstance(s, range)]
        ellipses = [i for i, part in enumerate(parts) if part is Ellipsis]
        if len(ellipses) > 1:
            raise IndexError("an index can only have a single ellipsis ('...')")
        if ellipses:
            i = ellipses[0]
            fill = (slice(None),) * max(0, len(free) - len(parts) + 1)
            parts = (*parts[:i], *fill, *parts[i + 1 :])
        if len(parts) > len(free):
            raise IndexError(f"too many indices for array: {len(parts)} for shape {self.shape}")
        select = list(self._select)
        for position, (axis, part) in enumerate(zip(free, parts, strict=False)):
            selected = cast(range, select[axis])
            if isinstance(part, slice):
                select[axis] = selected[part]
                continue
            try:
                index = operator.index(cast(SupportsIndex, part))
            except TypeError:
                raise TypeError(_index_type_error(part)) from None
            if not -len(selected) <= index < len(selected):
                raise IndexError(
                    f"index {index} is out of bounds for axis {position} with size {len(selected)}"
                )
            select[axis] = selected[index]
        return tuple(select)

    def _resolve(self, index: tuple[int, ...], cache: bool) -> Node:
        """The element at one index per axis, reached through cached nodes so identity holds."""
        root = self._root
        k = len(root._axes)
        node = root._element_at(index[:k], cache)
        for hop in self._hops:
            child = node._child(hop.name, node._type.child(self._context, hop.name), cache=cache)
            if hop.ndim:
                child = cast(NodeArray, child)._element_at(index[k : k + hop.ndim], cache)
                k += hop.ndim
            node = cast(Node, child)
        return node

    def _element_at(self, index: Sequence[int], cache: bool) -> Node:
        """A declared element by full index (whole-declaration views only)."""
        flat = 0
        for (dim, _), position in zip(self._axes, index, strict=True):
            flat = flat * dim + position
        element = self._cache.get(flat)
        return element if element is not None else self._flat_element(flat, cache)

    def _flat_element(self, flat: int, cache: bool) -> Node:
        """Create a declared element from its row-major index (whole-declaration views only)."""
        index, rest = [], flat
        for dim, _ in reversed(self._axes):
            rest, position = divmod(rest, dim)
            index.append(position)
        suffix = "".join(f"[{position}]" for position in reversed(index))
        element = _make_node(
            self._context,
            self._type.id,
            self.name + suffix,
            self._base + flat * self._axes[-1][1],
            self.path + suffix,
            self.parent,
        )
        if cache:
            self._cache[flat] = element
        return element

    def _elements(self) -> Iterator[Node]:
        """Every selected element in row-major order, with O(rank) state and no element cache."""
        axes = [(axis, selected) for axis, selected in enumerate(self._select) if isinstance(selected, range)]
        if any(not selected for _, selected in axes):
            return
        axes.reverse()  # Carry into the preceding axis when the last index wraps.
        index = [selected.start if isinstance(selected, range) else selected for selected in self._select]
        while True:
            yield self._resolve(tuple(index), False)
            for axis, selected in axes:
                following = index[axis] + selected.step
                if following in selected:
                    index[axis] = following
                    break
                index[axis] = selected.start
            else:
                return

    def _project(self, name: str) -> NodeArray:
        view = self._projections.get(name)
        if view is None:
            members = self._type.members
            member = members.get(name)
            if member is None:
                edge = self._type._index_children(self._context).get(name)
                if edge is None:
                    raise AttributeError(f"{self.path} elements have no member {name!r}")
                dims = self._context.database.dimensions(edge)
                hop = _Hop(name, len(dims), int(edge["offset"]), self._context.type(int(edge["type"])))
                member = members[name] = hop, _row_major(dims, int(edge["stride"]))
            hop, axes = member
            view = self._view(
                self._select + tuple(range(dim) for dim, _ in axes), (*self._hops, hop), self._axes + axes
            )
            self._projections[name] = view
        return view

    def _parent_view(self) -> NodeArray:
        """The register view holding this field view (fields add no axes)."""
        return self._view(self._select, self._hops[:-1])

    def _addresses(self) -> np.ndarray:
        """Element addresses with shape ``self.shape``: base + index * stride on every axis."""
        base, steps = self._base, []
        for (_, stride), selected in zip(self._axes, self._select, strict=True):
            if isinstance(selected, int):
                base += selected * stride
            else:
                indices = np.arange(selected.start, selected.stop, selected.step, dtype=np.int64)
                steps.append(indices.astype(np.uint64) * np.uint64(stride))
        addresses = np.full((), base, dtype=np.uint64)
        for axis, step in enumerate(steps):
            addresses = addresses + step.reshape([-1 if i == axis else 1 for i in range(len(steps))])
        return addresses

    def _registers(self, method: str) -> _Type:
        """This view's register layout; bulk ``method()`` needs register elements."""
        descriptor = self._type
        if descriptor.kind != REGISTER:
            raise AttributeError(
                f"{self.path} holds {_KIND_NAMES[descriptor.kind]}s: {method}() needs register elements; "
                "index an element or project onto a register member"
            )
        return descriptor

    def read(self) -> np.ndarray:
        """Read every element in batches; ``uint{regwidth}`` words for registers.

        Field views read their registers and return one-bit fields as
        ``bool`` and wider fields in the register's dtype. The access policy
        and the read side-effect guard are those of a scalar read.
        """
        descriptor = self._type
        if descriptor.kind != FIELD:
            return self._read_words()
        if not descriptor.access & READ:
            raise AccessError(self.path, descriptor.metadata["sw"])
        values = (self._parent_view()._read_words() >> descriptor.lsb) & ((1 << descriptor.width) - 1)
        return values.astype(bool) if descriptor.width == 1 else values

    def _read_words(self) -> np.ndarray:
        descriptor = self._registers("read")
        if not descriptor.access & READ:
            raise AccessError(self.path, "w" if descriptor.access & WRITE else "na")
        if descriptor.on_read:
            check_read_allowed(_ReadGuard(self.path, descriptor.on_read))
        master = self._context.require_master()
        words = _bulk_read(master, self._addresses().reshape(-1), descriptor.width // 8, descriptor.dtype)
        return words.reshape(self.shape)

    def write(self, value: npt.ArrayLike, /) -> None:
        """Write every element: an integer broadcasts, an array must broadcast to ``shape``.

        Register words are masked to the register width like
        ``Register.write`` and go out in batches. Field views read-modify-write
        their registers like ``Field.write``, one batched ``modify()``.
        """
        if self._type.kind == FIELD:
            self._parent_view().modify(**{self._hops[-1].name: value})
            return
        descriptor = self._registers("write")
        if not descriptor.access & WRITE:
            raise AccessError(self.path, "r" if descriptor.access & READ else "na")
        if isinstance(value, FieldValue):
            self.modify(int(value) << value.lsb, value.mask)
            return
        master = self._context.require_master()
        words = _words(value, self.shape, descriptor.width, self.path)
        _bulk_write(master, self._addresses().reshape(-1), words.reshape(-1), descriptor.width // 8)

    def modify(self, *args: npt.ArrayLike, **fields: npt.ArrayLike) -> None:
        """Read-modify-write every element like ``Register.modify``: ``(value, mask)`` or ``**fields``.

        Values broadcast to ``shape``, so ``arr.modify(mode=np.arange(len(arr)))``
        sets per-element values. Access checks and side-effect guards run once,
        before any bus traffic. Every read completes before any write, with
        master calls bounded to 65,536 elements; with nothing to carry over
        there is no read.
        """
        descriptor = self._registers("modify")
        if not descriptor.access & WRITE:
            raise AccessError(self.path, "r" if descriptor.access & READ else "na")
        dtype = _word_dtype(descriptor.width)
        if args:
            if fields or len(args) != 2:
                raise TypeError("modify() takes either (value, mask) or **fields")
            values = _words(args[0], self.shape, descriptor.width, self.path)
            mask = operator.index(cast(SupportsIndex, args[1])) & descriptor.mask
            if mask & ~descriptor.writable_mask:
                raise AccessError(self.path, "r", "modify() mask includes non-writable bits")
        else:
            if not fields:
                raise TypeError("modify() takes either (value, mask) or **fields")
            mask, values = 0, np.zeros(self.shape, dtype=dtype)
            for name, field_value in fields.items():
                field = descriptor.writable_field(self.path, name)
                field_path = f"{self.path}.{name}"
                values |= _field_values(field_value, self.shape, field.width, field_path, dtype) << field.lsb
                mask |= field.mask
        read = descriptor.rmw_read(self.path, mask, bool(descriptor.access & READ))
        master = self._context.require_master()
        addresses, values = self._addresses().reshape(-1), values.reshape(-1)
        bits: list[int | np.integer] = [
            mask,
            descriptor.side_effect_mask,
            descriptor.zero_neutral,
            descriptor.mask,
        ]
        if dtype.kind != "O":
            bits = [np.uint64(b) for b in bits]
        mask_bits, side_effects, neutral_ones, word_mask = bits
        width = descriptor.width // 8
        current = _bulk_read(master, addresses, width, dtype) if read else np.zeros(values.shape, dtype=dtype)
        payload = rmw_payload(current, values, mask_bits, side_effects, neutral_ones)
        _bulk_write(master, addresses, payload & word_mask, width)

    def structured_read(self) -> np.ndarray:
        """Read every register once into a structured array with one column per field.

        One-bit fields are ``bool`` columns and wider ones ``uint64``
        (``object`` above 64 bits), as in the native ``ArrayView.structured_read()``.
        """
        fields = self._registers("structured_read").fields
        words = self._read_words()
        result = np.empty(
            self.shape,
            dtype=[
                (name, bool if f.width == 1 else np.uint64 if f.width <= 64 else object)
                for name, f in fields.items()
            ],
        )
        for name, field in fields.items():
            result[name] = (words >> field.lsb) & ((1 << field.width) - 1)
        return result

    @overload
    def walk(
        self,
        *,
        kind: Literal["array"],
        include_fields: bool = ...,
        include_containers: bool = ...,
        include_mem: bool = ...,
    ) -> Iterator[NodeArray]: ...

    @overload
    def walk(
        self,
        *,
        kind: Literal["reg", "field", "mem"] | None = ...,
        include_fields: bool = ...,
        include_containers: bool = ...,
        include_mem: bool = ...,
    ) -> Iterator[Node]: ...

    def walk(
        self,
        *,
        kind: str | None = None,
        include_fields: bool = False,
        include_containers: bool = False,
        include_mem: bool = True,
    ) -> Iterator[Node | NodeArray]:
        """``Node.walk`` over every selected element; ``kind="array"`` yields this view first."""
        if kind is None:
            return self._walk(include_fields, include_containers, include_mem)
        return self._walk_kind(_walk_token(kind))

    def _walk(self, include_fields: bool, include_containers: bool, include_mem: bool) -> Iterator[Node]:
        for element in self._elements():
            yield from element._walk(include_fields, include_containers, include_mem)

    def _walk_kind(self, kind: str) -> Iterator[Node | NodeArray]:
        if kind == "array":
            yield self
        if self._context.has(self._type.id, kind):
            for element in self._elements():
                yield from element._walk_kind(kind)

    def __repr__(self) -> str:
        return f"<NodeArray {self.path} shape={self.shape}>"


def _row_major(dims: tuple[int, ...], stride: int) -> tuple[tuple[int, int], ...]:
    """(dimension, byte stride) per axis of a row-major array whose last axis steps by ``stride``."""
    return tuple((dim, stride * math.prod(dims[axis + 1 :])) for axis, dim in enumerate(dims))


def _selection_text(select: Sequence[int | range], axes: Sequence[tuple[int, int]]) -> str:
    """Index suffix of one array level: '' when whole, '[1][2]' for one element, else '[1:3, ::2]'."""
    parts = list(select)
    while parts and parts[-1] == range(axes[len(parts) - 1][0]):
        parts.pop()
    if all(isinstance(part, int) for part in parts):
        return "".join(f"[{part}]" for part in parts)
    texts = [
        str(part) if isinstance(part, int) else _range_text(part, axes[axis][0])
        for axis, part in enumerate(parts)
    ]
    return f"[{', '.join(texts)}]"


def _range_text(selected: range, dim: int) -> str:
    """Slice text of one axis selection without default bounds: ':', '2:5', '::-1'."""
    step = selected.step
    start = "" if selected.start == (0 if step > 0 else dim - 1) else selected.start
    stop = "" if (selected.stop >= dim if step > 0 else selected.stop < 0) else selected.stop
    return f"{start}:{stop}" if step == 1 else f"{start}:{stop}:{step}"


def _index_type_error(key: object) -> str:
    return (
        "array indices must be integers, slices, '...', tuples of those or member names; "
        f"got {type(key).__name__}"
    )


def _walk_token(kind: str) -> str:
    token = kind.lower()
    if token not in _WALK_KINDS:
        raise ValueError(f"walk(kind={kind!r}): expected None or one of {', '.join(map(repr, _WALK_KINDS))}")
    return token


def _word_dtype(width: int) -> np.dtype:
    """Working dtype for register words: uint64, or Python ints above 64 bits."""
    return np.dtype(object) if width > 64 else np.dtype(np.uint64)


def _integers(values: npt.ArrayLike, shape: tuple[int, ...], path: str) -> np.ndarray:
    """``values`` broadcast to ``shape``: a fixed-width integer array or an object array of ints."""
    array = np.asarray(values)
    if array.dtype.kind not in "biuO":
        # NumPy infers float64 for lists mixing negative and above-int64 ints; keep those exact.
        if isinstance(values, np.ndarray) or array.dtype.kind != "f":
            raise TypeError(f"{path} values must be integers, not {array.dtype}")
        array = np.asarray(values, dtype=object)
    if array.dtype.kind == "O":
        try:
            exact = [operator.index(value) for value in array.reshape(-1).tolist()]
        except TypeError:
            raise TypeError(f"{path} values must be integers") from None
        array = np.array(exact, dtype=object).reshape(array.shape)
    try:
        return np.broadcast_to(array, shape)
    except ValueError:
        raise ValueError(f"{path}: cannot broadcast values of shape {array.shape} to {shape}") from None


def _words(values: npt.ArrayLike, shape: tuple[int, ...], width: int, path: str) -> np.ndarray:
    """Register words as ``Register.write`` makes them: ``int(value) & mask`` (negative values wrap)."""
    array = _integers(values, shape, path)
    mask = (1 << width) - 1
    if width > 64 or array.dtype.kind == "O":
        words = np.array([int(value) & mask for value in array.reshape(-1).tolist()], dtype=object)
        return words.reshape(shape).astype(_word_dtype(width))
    return array.astype(np.uint64) & np.uint64(mask)


def _field_values(
    values: npt.ArrayLike, shape: tuple[int, ...], width: int, path: str, dtype: np.dtype
) -> np.ndarray:
    """Field values for ``modify()``: ValueError unless each is an unsigned ``width``-bit integer."""
    array = _integers(values, shape, path)
    if array.size:
        if array.dtype.kind == "O":
            low, high = min(array.reshape(-1).tolist()), max(array.reshape(-1).tolist())
        else:
            low, high = int(array.min()), int(array.max())
        if low < 0 or high >= 1 << width:
            raise ValueError(f"{path} requires an unsigned {width}-bit value")
    return array.astype(dtype)


def _bulk_read(master: MasterBase, addresses: np.ndarray, width: int, dtype: np.dtype) -> np.ndarray:
    """Read ``width``-byte words at ``addresses`` in order, ``_BATCH`` per master call."""
    result = np.empty(len(addresses), dtype=dtype)
    fast = getattr(master, "read_many_numpy", None) if dtype.kind != "O" else None
    for first in range(0, len(addresses), _BATCH):
        chunk = addresses[first : first + _BATCH]
        if callable(fast):
            values = fast(chunk, np.full(len(chunk), width, dtype=np.uint32))
        else:
            values = master.read_many([AccessOp(address, 0, width) for address in chunk.tolist()])
        result[first : first + len(chunk)] = values
    return result


def _bulk_write(master: MasterBase, addresses: np.ndarray, values: np.ndarray, width: int) -> None:
    """Write ``width``-byte words in address-list order, ``_BATCH`` per master call."""
    fast = getattr(master, "write_many_numpy", None) if values.dtype.kind != "O" else None
    for first in range(0, len(addresses), _BATCH):
        chunk, payload = addresses[first : first + _BATCH], values[first : first + _BATCH]
        if callable(fast):
            fast(chunk, payload, np.full(len(chunk), width, dtype=np.uint32))
        else:
            master.write_many(
                [AccessOp(a, v, width) for a, v in zip(chunk.tolist(), payload.tolist(), strict=True)]
            )


class Memory(Node):
    """A lazy memory window with bounded, contiguous master batches.

    Integer access transfers one word; slices are NumPy snapshots, not live views.
    Array-of-memory navigation remains lazy. Word strides follow SystemRDL's
    power-of-two storage slots, including unusual widths such as 24 bits.
    """

    def __init__(
        self,
        context: _Context,
        type_id: int,
        name: str,
        address: int,
        path: str,
        parent: Node | None = None,
    ) -> None:
        super().__init__(context, type_id, name, address, path, parent)
        self.size = self.size_bytes = int(self._type.row["size"])
        self.width = self.memwidth = self.word_width = self._type.width
        entries: int | None = self._type.metadata.get("entries")
        self.entries = self.mementries = self.depth = entries
        self.base_address = address
        self.is_readable = bool(self._type.access & READ)
        self.is_writable = bool(self._type.access & WRITE)
        self._width_bytes = (self.width + 7) // 8
        self.stride = self.size // self.entries if self.entries is not None else 0
        self._mask = (1 << self.width) - 1
        self._dtype = np.dtype(
            object if self.width > 64 else f"u{next(w for w in (1, 2, 4, 8) if w * 8 >= self.width)}"
        )

    def _require_geometry(self) -> int:
        entries = self.entries
        if not self.width or entries is None:
            raise NotSupportedError(
                f"{self.path}: legacy database lacks memory geometry/access policy; re-export the RDL"
            )
        return entries

    def __len__(self) -> int:
        return self._require_geometry()

    def _index(self, index: int) -> int:
        entries = self._require_geometry()
        index = operator.index(index)
        if index < 0:
            index += entries
        if not 0 <= index < entries:
            raise IndexError(f"{self.path}: memory index {index} out of range")
        return index

    def _range(self, start: int, count: int | None) -> tuple[int, int]:
        entries = self._require_geometry()
        start = operator.index(start)
        count = entries - start if count is None else operator.index(count)
        if start < 0 or count < 0 or start > entries or count > entries - start:
            raise IndexError(f"{self.path}: memory range ({start}, {count}) out of bounds")
        return start, count

    def _slice(self, index: slice) -> tuple[int, int]:
        start, stop, step = index.indices(len(self))
        if step != 1:
            raise ValueError("Memory slices require unit stride")
        return start, max(0, stop - start)

    def _check_access(self, write: bool) -> None:
        self._require_geometry()
        if not (self.is_writable if write else self.is_readable):
            raise AccessError(self.path, self._type.metadata["sw"])

    @overload
    def __getitem__(self, index: str, /) -> Node | NodeArray: ...

    @overload
    def __getitem__(self, index: slice, /) -> np.ndarray: ...

    @overload
    def __getitem__(self, index: int, /) -> int: ...

    def __getitem__(self, index: int | slice | str, /) -> int | np.ndarray | Node | NodeArray:
        if isinstance(index, str):
            return super().__getitem__(index)
        if isinstance(index, slice):
            start, count = self._slice(index)
            return self.read(start, count)
        index = self._index(index)
        self._check_access(False)
        return (
            self._context.require_master().read(
                self.address + index * self.stride,
                self._width_bytes,
            )
            & self._mask
        )

    @overload
    def __setitem__(self, index: int, value: int, /) -> None: ...

    @overload
    def __setitem__(self, index: slice, value: int | Sequence[int] | np.ndarray, /) -> None: ...

    def __setitem__(self, index: int | slice, value: int | Sequence[int] | np.ndarray, /) -> None:
        if isinstance(index, slice):
            start, count = self._slice(index)
            self.write(value, start, count)
            return
        index = self._index(index)
        self._check_access(True)
        value = operator.index(cast(int, value))
        if not 0 <= value <= self._mask:
            raise ValueError(f"{self.path} requires unsigned {self.width}-bit words")
        self._context.require_master().write(
            self.address + index * self.stride,
            value,
            self._width_bytes,
        )

    def __iter__(self) -> Iterator[int]:
        for index in range(len(self)):
            yield self[index]

    def read(self, start: int = 0, count: int | None = None, *, batch_size: int = 65536) -> np.ndarray:
        """Read all or a strict word range; each contiguous chunk uses read_many."""
        start, count = self._range(start, count)
        self._check_access(False)
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        result = np.empty(count, dtype=self._dtype)
        master = self._context.require_master()
        for first in range(0, count, batch_size):
            stop = min(first + batch_size, count)
            base = self.address + (start + first) * self.stride
            ops = [AccessOp(base + i * self.stride, width=self._width_bytes) for i in range(stop - first)]
            result[first:stop] = master.read_many(ops)
        result &= self._mask
        return result

    def write(
        self,
        values: int | Sequence[int] | np.ndarray,
        start: int = 0,
        count: int | None = None,
        *,
        batch_size: int = 65536,
    ) -> None:
        """Write a vector or broadcast a scalar, validating the entire range first."""
        self._check_access(True)
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        values = np.asarray(values)
        if values.ndim > 1:
            raise ValueError("Memory writes require a scalar or one-dimensional array")
        if values.ndim and count is None:
            count = len(values)
        start, count = self._range(start, count)
        if values.ndim and len(values) != count:
            raise ValueError("Memory write value count does not match the selected range")
        if values.size and values.dtype.kind not in "biuO":
            raise TypeError("Memory words must be integers")
        if values.dtype.kind == "O" or values.ndim == 0:
            for value in values.reshape(-1):
                if not 0 <= operator.index(value) <= self._mask:
                    raise ValueError(f"{self.path} requires unsigned {self.width}-bit words")
        elif np.any(values < 0) or (self.width < 64 and np.any(values > self._mask)):
            raise ValueError(f"{self.path} requires unsigned {self.width}-bit words")
        if values.ndim == 0:
            values = np.broadcast_to(values, (count,))
        master = self._context.require_master()
        for first in range(0, count, batch_size):
            stop = min(first + batch_size, count)
            base = self.address + (start + first) * self.stride
            ops = [
                AccessOp(base + i * self.stride, int(v), self._width_bytes)
                for i, v in enumerate(values[first:stop])
            ]
            master.write_many(ops)

    def read_block(self, start: int, count: int) -> np.ndarray:
        return self.read(start, count)

    def write_block(self, start: int, values: Sequence[int] | np.ndarray) -> None:
        self.write(values, start)


class _ReadGuard:
    def __init__(self, path: str, on_read: str) -> None:
        self.info = self
        self.path, self.on_read = path, on_read


class Register(Node):
    def __init__(
        self,
        context: _Context,
        type_id: int,
        name: str,
        address: int,
        path: str,
        parent: Node | None = None,
    ) -> None:
        super().__init__(context, type_id, name, address, path, parent)
        descriptor = self._type
        self.width = descriptor.width
        self.is_readable, self.is_writable = bool(descriptor.access & READ), bool(descriptor.access & WRITE)
        self._width_bytes = self.width // 8
        self._mask = (1 << self.width) - 1
        self._read_guard = _ReadGuard(path, descriptor.on_read) if descriptor.on_read else None

    def _check_write(self) -> None:
        if not self.is_writable:
            raise AccessError(self.path, "r" if self.is_readable else "na")

    def _value(self, value: int) -> RegisterValue:
        return RegisterValue(
            value,
            address=self.address,
            width=self.width,
            fields_normalized=self._type.field_meta,
            name=self.name,
            path=self.path,
            description=self.description,
        )

    @overload
    def read(self, *, raw: Literal[True]) -> int: ...

    @overload
    def read(self, *, raw: Literal[False] = ...) -> RegisterValue: ...

    @overload
    def read(self, *, raw: bool) -> int | RegisterValue: ...

    def read(self, *, raw: bool = False) -> int | RegisterValue:
        if not self.is_readable:
            raise AccessError(self.path, "w" if self.is_writable else "na")
        if self._read_guard is not None:
            check_read_allowed(self._read_guard)
        value = self._context.require_master().read(self.address, self._width_bytes)
        return value if raw else self._value(value)

    @overload
    def peek(self, *, raw: Literal[True]) -> int: ...

    @overload
    def peek(self, *, raw: Literal[False] = ...) -> RegisterValue: ...

    @overload
    def peek(self, *, raw: bool) -> int | RegisterValue: ...

    def peek(self, *, raw: bool = False) -> int | RegisterValue:
        if not self.is_readable:
            raise AccessError(self.path, "w" if self.is_writable else "na")
        master = self._context.require_master()
        if self._read_guard is None:
            # Without a read side effect a plain read is a faithful peek, so
            # masters with no peek seam (a generated module's own) work too.
            value = getattr(master, "peek", master.read)(self.address, self._width_bytes)
        elif getattr(master, "can_peek", False):
            value = master.peek(self.address, self._width_bytes)
        else:
            raise NotSupportedError(f"Master does not advertise non-destructive peek for {self.path}")
        return value if raw else self._value(value)

    def write(self, value: int, *, raw: bool = False) -> None:
        self._check_write()
        if isinstance(value, FieldValue) and not raw:
            self.modify(int(value) << value.lsb, value.mask)
            return
        self._context.require_master().write(self.address, int(value) & self._mask, self._width_bytes)

    @overload
    def modify(self, value: int, mask: int, /) -> None: ...

    @overload
    def modify(self, /, **fields: int) -> None: ...

    def modify(self, /, *args: int, **fields: int) -> None:
        """Update normal fields or emit special-write masks without unsafe RMW.

        A w1c/w1s/w1t field receives literal action bits, not a desired final
        value. Untouched special-write fields receive their neutral value.
        Every other bit is written back as read: untouched plain fields,
        read-only fields and bits no field describes (the rule the native
        backend shares; see ``peakrdl_pybind11._rmw``). The read is skipped
        when there is nothing to carry over.
        Implicit reads of destructive registers and unpreservable write-only
        fields are rejected before touching the bus; use write() explicitly.
        """
        self._check_write()
        descriptor = self._type
        if args:
            if fields or len(args) != 2:
                raise TypeError("modify() takes either (value, mask) or **fields")
            value, mask = (operator.index(v) & self._mask for v in args)
            if mask & ~descriptor.writable_mask:
                raise AccessError(self.path, "r", "modify() mask includes non-writable bits")
        else:
            if not fields:
                raise TypeError("modify() takes either (value, mask) or **fields")
            value = mask = 0
            for name, field_value in fields.items():
                field = descriptor.writable_field(self.path, name)
                field_value = operator.index(field_value)
                if not 0 <= field_value < 1 << field.width:
                    raise _field_range_error(f"{self.path}.{name}", field_value, field.width)
                mask |= ((1 << field.width) - 1) << field.lsb
                value |= field_value << field.lsb
        read = descriptor.rmw_read(self.path, mask, self.is_readable)
        master = self._context.require_master()
        current = master.read(self.address, self._width_bytes) if read else 0
        payload = rmw_payload(current, value, mask, descriptor.side_effect_mask, descriptor.zero_neutral)
        master.write(self.address, payload & self._mask, self._width_bytes)

    def write_fields(self, /, **fields: int) -> None:
        self.modify(**fields)


class Field(Node):
    """The schema restricts fields to register parents; the generic parent slot also models roots."""

    def __init__(
        self,
        context: _Context,
        type_id: int,
        name: str,
        address: int,
        path: str,
        parent: Register,
    ) -> None:
        super().__init__(context, type_id, name, address, path, parent)
        self.width, self.lsb = self._type.width, self._type.lsb
        self.msb = self.lsb + self.width - 1
        self.mask = ((1 << self.width) - 1) << self.lsb
        self.is_readable = bool(self._type.access & READ)
        self.is_writable = bool(self._type.access & WRITE)
        self.on_read, self.on_write = self._type.on_read, self._type.on_write

    @overload
    def read(self, *, raw: Literal[True]) -> int: ...

    @overload
    def read(self, *, raw: Literal[False] = ...) -> FieldValue: ...

    @overload
    def read(self, *, raw: bool) -> int | FieldValue: ...

    def read(self, *, raw: bool = False) -> int | FieldValue:
        if not self.is_readable:
            raise AccessError(self.path, self._type.metadata["sw"])
        parent = cast(Register, self.parent)
        value = (parent.read(raw=True) & self.mask) >> self.lsb
        return (
            value
            if raw
            else FieldValue(
                value,
                lsb=self.lsb,
                width=self.width,
                name=self.name,
                register_path=parent.path,
                encode=self._type.encode,
                description=self.description,
            )
        )

    def write(self, value: int, *, raw: bool = False) -> None:
        cast(Register, self.parent).modify(**{self.name: value})

    @overload
    def peek(self, *, raw: Literal[True]) -> int: ...

    @overload
    def peek(self, *, raw: Literal[False] = ...) -> FieldValue: ...

    @overload
    def peek(self, *, raw: bool) -> int | FieldValue: ...

    def peek(self, *, raw: bool = False) -> int | FieldValue:
        if not self.is_readable:
            raise AccessError(self.path, self._type.metadata["sw"])
        parent = cast(Register, self.parent)
        value = (parent.peek(raw=True) & self.mask) >> self.lsb
        return (
            value
            if raw
            else FieldValue(
                value,
                lsb=self.lsb,
                width=self.width,
                name=self.name,
                register_path=parent.path,
                encode=self._type.encode,
            )
        )


def _item_child(node: Node | NodeArray, name: str) -> Node | NodeArray:
    """Path step: RDL children of nodes; attribute projections of arrays."""
    if not isinstance(node, Node):
        return _attribute_child(node, name)
    try:
        edge = node._type.child(node._context, name)
    except AttributeError:
        raise KeyError(name) from None
    return node._child(name, edge)


def _addresses(values: Sequence[int] | np.ndarray) -> np.ndarray:
    array = np.asarray(values)
    if array.size and (array.dtype.kind not in "iu" or np.any(array < 0)):
        raise ValueError("Addresses must be non-negative integers")
    return array.astype(np.uint64, copy=False)


def _make_node(
    context: _Context,
    type_id: int,
    name: str,
    address: int,
    path: str,
    parent: Node | None,
) -> Node:
    kind = int(context.database.types[type_id]["kind"])
    if kind == FIELD:
        # The compiler/database schema permits fields only under registers.
        return Field(context, type_id, name, address, path, cast(Register, parent))
    cls = Register if kind == REGISTER else Memory if kind == MEMORY else Node
    return cls(context, type_id, name, address, path, parent)


def create(database: RegisterDatabase, *, master: MasterBase | None = None) -> Node:
    """Create a root proxy in constant space; attach a master now or later."""
    context = _Context(database, None)
    soc = _make_node(context, database.root_type, database.name, database.address, database.name, None)
    if master is not None:
        soc.attach_master(master)
    return soc


def load(path: str | Path, *, master: MasterBase | None = None) -> Node:
    """Load compact data and create a navigable SoC with no compiler/build step."""
    return create(load_database(path), master=master)
