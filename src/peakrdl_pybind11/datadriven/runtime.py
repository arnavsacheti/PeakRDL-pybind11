"""Lazy, cached navigation and policy-aware I/O over compact register tables."""

from __future__ import annotations

import math
import operator
from collections.abc import Iterator, Sequence
from enum import IntEnum
from pathlib import Path
from typing import Literal, cast, overload

import numpy as np

from .._rmw import NEUTRAL_ONE, NO_NEUTRAL, rmw_payload
from ..masters.base import AccessOp, MasterBase
from ..runtime.errors import AccessError, NotSupportedError, SideEffectError
from ..runtime.routing import _attribute_child, resolve_path
from ..runtime.side_effects import check_read_allowed
from ..runtime.values import FieldValue, RegisterValue, _field_range_error
from .database import FIELD, MEMORY, ON_READ, ON_WRITE, READ, REGISTER, WRITE, RegisterDatabase, load_database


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
        self.fields: dict[str, _Type] = {}
        self.field_meta: dict[str, dict] = {}
        self.normal_mask = self.write_only_mask = self.zero_neutral = self.unneutral = 0
        self.side_effect_mask = 0
        if self.kind == REGISTER:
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
                mask = ((1 << field.width) - 1) << field.lsb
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


class _Context:
    def __init__(self, database: RegisterDatabase, master: MasterBase | None) -> None:
        self.database, self.master = database, master
        self.types: dict[int, _Type] = {}

    def type(self, type_id: int) -> _Type:
        if type_id not in self.types:
            self.types[type_id] = _Type(self, type_id)
        return self.types[type_id]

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

    def walk(
        self,
        *,
        include_fields: bool = False,
        include_containers: bool = False,
        include_mem: bool = True,
    ) -> Iterator[Node]:
        """Depth-first registers and memory windows; never enumerate memory words.

        Walking a million elements does not retain a million proxies. Array
        elements are visited in SystemRDL row-major order, with the last index
        varying fastest.
        """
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
            yield from child.walk(
                include_fields=include_fields,
                include_containers=include_containers,
                include_mem=include_mem,
            )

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


class NodeArray:
    """A lazy row-major array; both arr[i][j] and arr[i, j] work."""

    def __init__(
        self,
        context: _Context,
        edge: np.void,
        name: str,
        address: int,
        path: str,
        parent: Node,
        shape: tuple[int, ...] | None = None,
    ) -> None:
        self._context, self._edge, self.parent = context, edge, parent
        self.name, self.address, self.path = name, address, path
        self.shape = context.database.dimensions(edge) if shape is None else shape
        self._cache: dict[int, Node | NodeArray] = {}

    def __len__(self) -> int:
        return self.shape[0]

    def _element(self, index: int, *, cache: bool = True) -> Node | NodeArray:
        index = operator.index(index)
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError(index)
        if index in self._cache:
            return self._cache[index]
        remainder = self.shape[1:]
        offset = index * math.prod(remainder) * int(self._edge["stride"])
        name, path = f"{self.name}[{index}]", f"{self.path}[{index}]"
        if remainder:
            child = NodeArray(
                self._context, self._edge, name, self.address + offset, path, self.parent, remainder
            )
        else:
            child = _make_node(
                self._context, int(self._edge["type"]), name, self.address + offset, path, self.parent
            )
        if cache:
            self._cache[index] = child
        return child

    def __getitem__(self, index: int | tuple[int, ...]) -> Node | NodeArray:
        if isinstance(index, tuple):
            if not index or len(index) > len(self.shape):
                raise IndexError(index)
            child: Node | NodeArray = self
            for part in index:
                # The rank check ensures every intermediate proxy is an array.
                child = cast(NodeArray, child)._element(part)
            return child
        return self._element(index)

    def __iter__(self) -> Iterator[Node | NodeArray]:
        for index in range(len(self)):
            yield self._element(index, cache=False)

    def walk(
        self,
        *,
        include_fields: bool = False,
        include_containers: bool = False,
        include_mem: bool = True,
    ) -> Iterator[Node]:
        for child in self:
            yield from child.walk(
                include_fields=include_fields,
                include_containers=include_containers,
                include_mem=include_mem,
            )

    def __repr__(self) -> str:
        return f"<NodeArray {self.path} shape={self.shape}>"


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
            writable = 0
            for field in descriptor.fields.values():
                if field.access & WRITE:
                    writable |= ((1 << field.width) - 1) << field.lsb
            if mask & ~writable:
                raise AccessError(self.path, "r", "modify() mask includes non-writable bits")
        else:
            if not fields:
                raise TypeError("modify() takes either (value, mask) or **fields")
            value = mask = 0
            for name, field_value in fields.items():
                if name not in descriptor.fields:
                    raise AttributeError(f"Unknown field {name!r} on {self.path}")
                field = descriptor.fields[name]
                if not field.access & WRITE:
                    raise AccessError(f"{self.path}.{name}", field.metadata["sw"])
                field_value = operator.index(field_value)
                if not 0 <= field_value < 1 << field.width:
                    raise _field_range_error(f"{self.path}.{name}", field_value, field.width)
                mask |= ((1 << field.width) - 1) << field.lsb
                value |= field_value << field.lsb
        if descriptor.unneutral & ~mask:
            raise SideEffectError(self.path, "Untouched write-side-effect fields have no neutral write value")
        preserve = descriptor.normal_mask & ~mask
        if preserve & descriptor.write_only_mask:
            raise AccessError(self.path, "w", "Cannot preserve untouched write-only fields; use write()")
        master = self._context.require_master()
        side_effects = descriptor.side_effect_mask
        current = 0
        if self._mask & ~(mask | side_effects):  # Something to carry over as read.
            if descriptor.on_read:
                # A destructive read is only worth refusing for fields software
                # owns; read-only and undescribed bits are then written as zero.
                if preserve:
                    raise SideEffectError(
                        self.path, "Implicit read-modify-write would trigger a read side effect"
                    )
            elif self.is_readable:
                current = master.read(self.address, self._width_bytes)
        payload = rmw_payload(current, value, mask, side_effects, descriptor.zero_neutral) & self._mask
        master.write(self.address, payload, self._width_bytes)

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
