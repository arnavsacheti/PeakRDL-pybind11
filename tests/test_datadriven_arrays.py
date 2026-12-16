"""Array views on the build-free backend: NumPy-style indexing, bulk I/O and parity.

``NodeArray`` is a lazy view. Slicing records one range per axis and creates
no element objects; bulk ``read``/``write``/``modify`` compute the element
addresses with NumPy and go through the master's ``read_many``/``write_many``.
A view operation must act like the scalar ``Register``/``Field`` operation on
each element: same access policy, same side-effect guards and the same values
on the bus, except that a read-modify-write issues all of its reads before
all of its writes. The last section compares a real native build of the same
RDL: same values, same bus traffic, same errors.
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from systemrdl import RDLCompiler
from systemrdl.node import RootNode

from peakrdl_pybind11.datadriven import Node, NodeArray, RegisterDatabase, build_database, create
from peakrdl_pybind11.masters import CallbackMaster
from peakrdl_pybind11.masters.base import AccessOp, MasterBase
from peakrdl_pybind11.runtime.errors import AccessError, SideEffectError
from peakrdl_pybind11.runtime.side_effects import no_side_effects
from peakrdl_pybind11.runtime.values import FieldValue
from tests._generated_build import build_generated_module

# Instances both backends can build: arrays at the root only (the native
# runtime does not wrap arrays nested in arrayed blocks).
SHARED = """
    reg lut_t {
        field { sw=rw; hw=r; } en[0:0] = 0;
        field { sw=rw; hw=r; } mode[3:1] = 0;
        field { sw=rw; hw=w; woclr; } done[8:8] = 0;
        field { sw=r; hw=w; } status[15:12];
        field { sw=rw; hw=r; } data[31:16] = 0;
    };
    reg word_t { field { sw=rw; hw=r; } v[31:0] = 0; };
    lut_t lut[8] @ 0x100;
    word_t grid[3][4] @ 0x200;
    word_t cube[2][3][4] @ 0x300;
    reg { regwidth = 16; field { sw=rw; hw=r; } v[11:0] = 0; } half[2][3] @ 0x400;
    regfile chan_t {
        reg { field { sw=rw; hw=r; } enable[0:0] = 0; field { sw=rw; hw=r; } lvl[7:4] = 0; } config @ 0x0;
        reg { field { sw=r; hw=w; } busy[0:0]; } stat @ 0x4;
    };
    chan_t channel[4] @ 0x500;
    reg { regwidth = 8; field { sw=rw; hw=r; } b[6:0] = 0; } bytes[4] @ 0x800;
    reg { regwidth = 64; field { sw=rw; hw=r; } q[62:0] = 0; } wide[2] @ 0x900;
    mem m_t { memwidth = 32; mementries = 4; sw = rw; };
    external m_t banks[2] @ 0x1000 += 0x10;
"""

# Data-backend only: nested arrays, policies, registers wider than 64 bits,
# API-colliding member names, registers inside memories, a million elements.
EXTRA = """
    regfile { word_t regs[2][3] @ 0x0 += 4; } blk[4] @ 0x2000 += 0x20;
    reg { field { sw=w; hw=r; } cmd[31:0] = 0; } wo[4] @ 0x3000;
    reg { field { sw=r; hw=w; } val[31:0]; } ro[4] @ 0x3100;
    reg { field { sw=rw; hw=w; onread=rclr; } pending[0:0] = 0; field { sw=rw; hw=r; } mask[1:1] = 0; } irq[4] @ 0x3200;
    reg { field { sw=rw; hw=w; onwrite=wclr; } clr[0:0] = 0; field { sw=rw; hw=r; } keep[1:1] = 0; } wipe[2] @ 0x3300;
    reg { field { sw=w; hw=r; } wonly[0:0] = 0; field { sw=rw; hw=r; } other[1:1] = 0; } womix[2] @ 0x3400;
    reg { regwidth = 128; field { sw=rw; hw=r; } lo[59:0] = 0; field { sw=rw; hw=r; } hi[127:64] = 0; } huge[2] @ 0x3500;
    reg { field { sw=rw; hw=r; } read[7:0] = 0; field { sw=rw; hw=r; } shape[15:8] = 0; } named[2] @ 0x3600;
    mem mr_t { memwidth = 32; mementries = 4; sw = rw; word_t entry @ 0x0; };
    external mr_t rams[2] @ 0x4000 += 0x10;
    word_t million[1048576] @ 0x10000000;
"""

DATA_RDL = f"addrmap views_soc {{ {SHARED} {EXTRA} }};"
PARITY_SOC = "views_parity_soc"
PARITY_RDL = f"addrmap {PARITY_SOC} {{ {SHARED} }};"


def _compile(workdir: Path, text: str, name: str) -> RootNode:
    path = workdir / f"{name}.rdl"
    path.write_text(text)
    compiler = RDLCompiler()
    compiler.compile_file(str(path))
    return compiler.elaborate()


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> RootNode:
    return _compile(tmp_path_factory.mktemp("views"), DATA_RDL, "views_soc")


@pytest.fixture(scope="module")
def database(root: RootNode) -> RegisterDatabase:
    return build_database(root)


class Bus:
    """Storage that logs every access; unwritten words read as a width-masked pattern."""

    def __init__(self, memory: dict[int, int] | None = None, pattern: int = 0) -> None:
        self.memory = dict(memory or {})
        self.pattern = pattern
        self.log: list[tuple[str, int, int]] = []

    def read(self, address: int, width: int) -> int:
        value = self.memory.get(address, self.pattern & ((1 << (8 * width)) - 1))
        self.log.append(("R", address, value))
        return value

    def write(self, address: int, value: int, width: int) -> None:
        self.log.append(("W", address, value))
        self.memory[address] = value


class Echo(MasterBase):
    """Reads return the address, so a bulk read shows which elements a view selects."""

    def read(self, address: int, width: int) -> int:
        return address

    def write(self, address: int, value: int, width: int) -> None:
        raise AssertionError("unexpected write")


def make(database: RegisterDatabase, bus: Bus | None = None) -> tuple[Any, Bus]:
    bus = bus or Bus()
    return create(database, master=CallbackMaster(bus.read, bus.write)), bus


def reads_then_writes(log: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """One batched read-modify-write: every read in order, then every write in order."""
    return [entry for entry in log if entry[0] == "R"] + [entry for entry in log if entry[0] == "W"]


# ---------------------------------------------------------------------------
# Indexing: NumPy semantics, computed lazily
# ---------------------------------------------------------------------------

# (expression under ``soc``, RDL path template of one element) per view.
INDEXED = {
    "lut": "views_soc.lut[{}]",
    "grid": "views_soc.grid[{}][{}]",
    "cube": "views_soc.cube[{}][{}][{}]",
    "channel.config": "views_soc.channel[{}].config",
    "blk.regs": "views_soc.blk[{}].regs[{}][{}]",
    "rams.entry": "views_soc.rams[{}].entry",
}
PART = st.one_of(st.integers(-6, 6), st.slices(6), st.just(Ellipsis))
KEY = st.one_of(PART, st.lists(PART, max_size=4).map(tuple))


def _view(soc: Node | NodeArray, expression: str) -> Node | NodeArray:
    target = soc
    for name in expression.split("."):
        target = getattr(target, name)
    return target


@pytest.fixture(scope="module")
def golden(root: RootNode, database: RegisterDatabase) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Per view: element addresses and paths from SystemRDL's own unrolled tree."""
    soc = create(database)
    tables = {}
    for expression, template in INDEXED.items():
        shape = _view(soc, expression).shape
        paths = np.empty(shape, dtype=object)
        addresses = np.empty(shape, dtype=object)
        for index in np.ndindex(shape):
            paths[index] = template.format(*index)
            addresses[index] = root.find_by_path(paths[index]).absolute_address
        tables[expression] = addresses, paths
    return tables


def _select(table: np.ndarray, key: object) -> np.ndarray:
    """NumPy's selection, kept as an array even when it is one element."""
    return np.asarray(table[key], dtype=object)


def _check_selection(result: Node | NodeArray, addresses: np.ndarray, paths: np.ndarray) -> None:
    if addresses.ndim == 0:
        assert (result.address, result.path) == (addresses[()], paths[()])
        return
    assert isinstance(result, NodeArray)
    assert result.shape == addresses.shape
    assert np.array_equal(result.read(), addresses.astype(np.uint64))


@settings(max_examples=300, deadline=None)
@given(expression=st.sampled_from(sorted(INDEXED)), first=KEY, second=KEY)
def test_indexing_matches_numpy_on_every_view_kind(
    database: RegisterDatabase,
    golden: dict[str, tuple[np.ndarray, np.ndarray]],
    expression: str,
    first: object,
    second: object,
) -> None:
    soc = create(database, master=Echo())
    addresses, paths = golden[expression]
    view = _view(soc, expression)
    try:
        addresses, paths = _select(addresses, first), _select(paths, first)
    except IndexError:
        with pytest.raises(IndexError):
            view[first]
        return
    result = view[first]
    _check_selection(result, addresses, paths)
    if not isinstance(result, NodeArray):
        return
    try:
        addresses, paths = _select(addresses, second), _select(paths, second)
    except IndexError:
        with pytest.raises(IndexError):
            result[second]
        return
    _check_selection(result[second], addresses, paths)


def test_chained_tuple_and_projected_indexing_share_element_objects(database: RegisterDatabase) -> None:
    soc, _ = make(database)
    assert soc.grid[1, 2] is soc.grid[1][2] is soc.grid[-2, -2] is soc.grid[:, 2][1]
    assert soc.lut[2:5][0] is soc.lut[2] is soc.lut[::-1][-3]
    assert soc.blk.regs[1, 0, 2] is soc.blk[1].regs[0, 2] is soc.blk[1:3].regs[0][0][2]
    assert soc.channel.config[2] is soc.channel[2].config
    assert soc.lut.mode[3] is soc.lut[3].mode
    assert soc.blk.regs.shape == (4, 2, 3)
    # The projected view's axes are blk's, then regs': [:, 1] keeps blk[1:3] and row 1 of regs.
    assert soc.blk[1:3].regs[:, 1].path == "views_soc.blk[1:3].regs[1]"
    assert soc.blk.regs[:, :, 2].path == "views_soc.blk.regs[:, 2]"
    assert soc.grid[::-1, ::2].path == "views_soc.grid[::-1, ::2]"
    assert soc.grid[1].path == "views_soc.grid[1]"
    assert soc.channel[1:3].config.lvl.path == "views_soc.channel[1:3].config.lvl"


def test_slicing_a_million_elements_is_lazy(database: RegisterDatabase) -> None:
    soc, bus = make(database)
    million = soc.million
    tracemalloc.start()
    try:
        view = million[::-1][10:-10:3][5:100]
        _, slicing_peak = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        values = view.read()
        _, read_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    selected = range(1048576)[::-1][10:-10:3][5:100]
    assert view.shape == (len(selected),) == values.shape
    assert million._cache == {}
    # Slicing allocates no per-element state; reading 95 words does not
    # materialize anything proportional to the million declared elements.
    assert slicing_peak < 64 * 1024
    assert read_peak < 256 * 1024
    assert [address for _, address, _ in bus.log] == [0x1000_0000 + 4 * i for i in selected]


@pytest.mark.parametrize(
    "expression,key",
    [
        ("grid", (slice(None, None, -1), slice(None, None, 2))),
        ("cube", (1, slice(None, None, -1), slice(1, None, 2))),
        ("blk.regs", (slice(None, None, 2), 1, slice(None, None, -1))),
        ("grid", (slice(0, 0), slice(None))),
    ],
)
def test_view_walk_keeps_selected_row_major_order(
    database: RegisterDatabase,
    golden: dict[str, tuple[np.ndarray, np.ndarray]],
    expression: str,
    key: tuple[Any, ...],
) -> None:
    soc = create(database)
    addresses, paths = golden[expression]
    elements = list(_view(soc, expression)[key].walk(kind="reg"))
    assert [element.path for element in elements] == paths[key].reshape(-1).tolist()
    assert [element.address for element in elements] == addresses[key].reshape(-1).tolist()


def test_walking_a_million_elements_starts_lazily(database: RegisterDatabase) -> None:
    soc = create(database)
    million = soc.million
    tracemalloc.start()
    try:
        first = next(million.walk(kind="reg"))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert (first.path, first.address) == ("views_soc.million[0]", 0x1000_0000)
    assert million._cache == {}
    assert peak < 1024 * 1024


# ---------------------------------------------------------------------------
# Bulk I/O acts like the scalar operation on every element
# ---------------------------------------------------------------------------

# Each view, and the same elements reached one scalar index at a time.
VIEWS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], list[Any]]]] = {
    "lut[1:7:2]": (lambda s: s.lut[1:7:2], lambda s: [s.lut[i] for i in (1, 3, 5)]),
    "lut[2:6]": (lambda s: s.lut[2:6], lambda s: [s.lut[i] for i in (2, 3, 4, 5)]),
    "lut[::3]": (lambda s: s.lut[::3], lambda s: [s.lut[i] for i in (0, 3, 6)]),
    "lut[1:3]": (lambda s: s.lut[1:3], lambda s: [s.lut[1], s.lut[2]]),
    "lut[:2]": (lambda s: s.lut[:2], lambda s: [s.lut[0], s.lut[1]]),
    "grid[::-1, 1]": (lambda s: s.grid[::-1, 1], lambda s: [s.grid[2][1], s.grid[1][1], s.grid[0][1]]),
    "channel[1:3].config": (
        lambda s: s.channel[1:3].config,
        lambda s: [s.channel[1].config, s.channel[2].config],
    ),
    "channel.config": (lambda s: s.channel.config, lambda s: [s.channel[i].config for i in range(4)]),
    "blk[1:3].regs[:, 1]": (
        lambda s: s.blk[1:3].regs[:, 1],
        lambda s: [s.blk[i].regs[1][j] for i in (1, 2) for j in range(3)],
    ),
    "half": (lambda s: s.half, lambda s: [s.half[i][j] for i in range(2) for j in range(3)]),
    "bytes[1:]": (lambda s: s.bytes[1:], lambda s: [s.bytes[i] for i in (1, 2, 3)]),
    "huge": (lambda s: s.huge, lambda s: [s.huge[0], s.huge[1]]),
    "rams.entry": (lambda s: s.rams.entry, lambda s: [s.rams[0].entry, s.rams[1].entry]),
}

# (view, operation on the view, the same operation on element ``i``)
BULK_CASES: list[tuple[str, Callable[[Any], Any], Callable[[Any, int], Any]]] = [
    ("lut[1:7:2]", lambda v: v.read(), lambda e, i: e.read(raw=True)),
    ("grid[::-1, 1]", lambda v: v.read(), lambda e, i: e.read(raw=True)),
    ("half", lambda v: v.read(), lambda e, i: e.read(raw=True)),
    ("bytes[1:]", lambda v: v.read(), lambda e, i: e.read(raw=True)),
    ("huge", lambda v: v.read(), lambda e, i: e.read(raw=True)),
    ("rams.entry", lambda v: v.read(), lambda e, i: e.read(raw=True)),
    ("lut[1:7:2]", lambda v: v.mode.read(), lambda e, i: e.mode.read(raw=True)),
    ("channel.config", lambda v: v.enable.read(), lambda e, i: e.enable.read(raw=True)),
    ("lut[::3]", lambda v: v.write(np.array([1, -2, 1 << 33])), lambda e, i: e.write([1, -2, 1 << 33][i])),
    ("half", lambda v: v.write(np.arange(6).reshape(2, 3) * 0x1111), lambda e, i: e.write(i * 0x1111)),
    ("huge", lambda v: v.write(-1), lambda e, i: e.write(-1)),
    ("lut[2:6]", lambda v: v.mode.write(5), lambda e, i: e.mode.write(5)),
    ("lut[2:6]", lambda v: v.mode.write([1, 2, 3, 4]), lambda e, i: e.mode.write(i + 1)),
    ("lut[1:3]", lambda v: v.modify(mode=2, done=1), lambda e, i: e.modify(mode=2, done=1)),
    ("lut[1:3]", lambda v: v.modify(0x1_0000, 0xFFFF_0000), lambda e, i: e.modify(0x1_0000, 0xFFFF_0000)),
    (
        "lut[:2]",
        lambda v: v.write(FieldValue(3, lsb=1, width=3)),
        lambda e, i: e.write(FieldValue(3, lsb=1, width=3)),
    ),
    ("lut[:2]", lambda v: v.done.write(1), lambda e, i: e.done.write(1)),
    ("channel[1:3].config", lambda v: v.lvl.write(3), lambda e, i: e.lvl.write(3)),
    ("blk[1:3].regs[:, 1]", lambda v: v.v.write(7), lambda e, i: e.v.write(7)),
    ("huge", lambda v: v.modify(hi=5), lambda e, i: e.modify(hi=5)),
    ("bytes[1:]", lambda v: v.b.write([1, 2, 3]), lambda e, i: e.b.write(i + 1)),
]


@pytest.mark.parametrize(
    "view,operation,scalar", BULK_CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(BULK_CASES)]
)
def test_bulk_io_puts_the_scalar_values_on_the_bus(
    database: RegisterDatabase,
    view: str,
    operation: Callable[[Any], Any],
    scalar: Callable[[Any, int], Any],
) -> None:
    pattern = 0xA5C3_F00F_DEAD_BEEF_1234_5678_9ABC_DEF0
    soc, bus = make(database, Bus(pattern=pattern))
    reference, reference_bus = make(database, Bus(pattern=pattern))
    select, elements = VIEWS[view]
    result = operation(select(soc))
    expected = [scalar(element, i) for i, element in enumerate(elements(reference))]
    assert bus.log == reads_then_writes(reference_bus.log)
    assert bus.memory == reference_bus.memory
    if isinstance(result, np.ndarray):
        assert [int(value) for value in result.reshape(-1).tolist()] == [int(value) for value in expected]


def test_register_words_and_field_values_take_the_documented_dtypes(database: RegisterDatabase) -> None:
    soc, _ = make(database)
    assert soc.bytes.read().dtype == np.uint8
    assert soc.half.read().dtype == np.uint16
    assert soc.lut.read().dtype == np.uint32
    assert soc.wide.read().dtype == np.uint64
    assert soc.huge.read().dtype == object
    assert soc.lut.en.read().dtype == bool
    assert soc.lut.mode.read().dtype == np.uint32
    assert soc.grid[:, 1:].read().shape == (3, 3)


def test_structured_read_reads_each_register_once(database: RegisterDatabase) -> None:
    soc, bus = make(database, Bus(pattern=0x1234_5679))
    table = soc.lut[::4].structured_read()
    assert bus.log == [("R", 0x100, 0x1234_5679), ("R", 0x110, 0x1234_5679)]
    assert table.dtype.names == ("en", "mode", "done", "status", "data")
    assert table.dtype["en"] == np.dtype(bool) and table.dtype["data"] == np.dtype(np.uint64)
    assert table["en"].tolist() == [True, True]
    assert table["mode"].tolist() == [4, 4]
    assert table["status"].tolist() == [5, 5]
    assert table["data"].tolist() == [0x1234, 0x1234]


def test_batches_follow_the_master_and_skip_needless_reads(database: RegisterDatabase) -> None:
    class Batches(CallbackMaster):
        def __init__(self, bus: Bus) -> None:
            super().__init__(bus.read, bus.write)
            self.batches: list[tuple[str, int]] = []

        def read_many(self, ops: Sequence[AccessOp]) -> list[int]:
            self.batches.append(("R", len(ops)))
            return super().read_many(ops)

        def write_many(self, ops: Sequence[AccessOp]) -> None:
            self.batches.append(("W", len(ops)))
            super().write_many(ops)

    master = Batches(Bus())
    soc = create(database, master=master)
    soc.lut.modify(mode=1)
    soc.million[:70000].write(7)
    soc.million[:70000].modify(v=3)  # Every bit named: nothing to read back.
    soc.million[-5:].read()
    assert master.batches == [
        ("R", 8),
        ("W", 8),
        ("W", 65536),
        ("W", 4464),
        ("W", 65536),
        ("W", 4464),
        ("R", 5),
    ]


def test_modify_reads_the_entire_selection_before_writing(database: RegisterDatabase) -> None:
    count = 65537
    soc, bus = make(database, Bus(pattern=0xA5A5_0000))
    soc.million[:count].modify(3, 0xFF)
    assert len(bus.log) == 2 * count
    assert next(i for i, (kind, _, _) in enumerate(bus.log) if kind == "W") == count
    assert len(bus.memory) == count
    assert all(value == 0xA5A5_0003 for value in bus.memory.values())


def test_modify_late_read_failure_writes_no_elements(database: RegisterDatabase) -> None:
    class FailingBus(Bus):
        def read(self, address: int, width: int) -> int:
            if address == 0x1000_0000 + 4 * 65536:
                raise OSError("late read failed")
            return super().read(address, width)

    soc, bus = make(database, FailingBus(pattern=0xA5A5_0000))
    with pytest.raises(OSError, match="late read failed"):
        soc.million[:65537].modify(3, 0xFF)
    assert not bus.memory
    assert all(kind == "R" for kind, _, _ in bus.log)


@pytest.mark.parametrize(
    "operation",
    [lambda view: view.modify(v=3), lambda view: view.modify(3, 0xFFFF_FFFF)],
    ids=["field", "mask"],
)
def test_full_width_modify_needs_no_read(
    database: RegisterDatabase, operation: Callable[[Any], None]
) -> None:
    soc, bus = make(database)
    operation(soc.million[:3])
    assert bus.log == [("W", 0x1000_0000 + 4 * i, 3) for i in range(3)]


def test_numpy_masters_get_numpy_batches(database: RegisterDatabase) -> None:
    class NumpyMaster(MasterBase):
        def __init__(self) -> None:
            self.memory: dict[int, int] = {}
            self.calls: list[tuple[str, int]] = []

        def read(self, address: int, width: int) -> int:
            raise AssertionError("expected a NumPy batch")

        def write(self, address: int, value: int, width: int) -> None:
            raise AssertionError("expected a NumPy batch")

        def read_many_numpy(self, addresses: np.ndarray, widths: np.ndarray) -> np.ndarray:
            self.calls.append(("R", len(addresses)))
            assert set(widths.tolist()) <= {4}
            return np.array([self.memory.get(a, 0) for a in addresses.tolist()], dtype=np.uint64)

        def write_many_numpy(self, addresses: np.ndarray, values: np.ndarray, widths: np.ndarray) -> None:
            self.calls.append(("W", len(addresses)))
            self.memory.update(zip(addresses.tolist(), values.tolist(), strict=True))

    master = NumpyMaster()
    soc = create(database, master=master)
    soc.million[:70000] = np.arange(70000)
    assert np.array_equal(soc.million[69998:70002].read(), [69998, 69999, 0, 0])
    soc.lut[2:4].mode.write(3)
    assert master.memory[0x108] == master.memory[0x10C] == 6
    assert master.calls == [("W", 65536), ("W", 4464), ("R", 4), ("R", 2), ("W", 2)]


# ---------------------------------------------------------------------------
# Access policy and side-effect guards are the scalar ones
# ---------------------------------------------------------------------------

# (operation on the view, the same operation on its first element)
GUARD_CASES: list[tuple[str, Callable[[Any], Any], Callable[[Any], Any]]] = [
    ("read write-only", lambda s: s.wo.read(), lambda s: s.wo[0].read()),
    ("write read-only", lambda s: s.ro.write(1), lambda s: s.ro[0].write(1)),
    ("modify read-only", lambda s: s.ro.modify(val=1), lambda s: s.ro[0].modify(val=1)),
    ("field read write-only", lambda s: s.wo.cmd.read(), lambda s: s.wo[0].cmd.read()),
    ("field write read-only", lambda s: s.lut.status.write(1), lambda s: s.lut[0].status.write(1)),
    ("no neutral value", lambda s: s.wipe.modify(keep=1), lambda s: s.wipe[0].modify(keep=1)),
    ("unpreservable write-only", lambda s: s.womix.other.write(1), lambda s: s.womix[0].other.write(1)),
    ("destructive implicit read", lambda s: s.irq.mask.write(1), lambda s: s.irq[0].mask.write(1)),
    ("field value too wide", lambda s: s.lut.mode.write(8), lambda s: s.lut[0].mode.write(8)),
    (
        "negative field value",
        lambda s: s.lut.modify(mode=[0, -1, 0, 0, 0, 0, 0, 0]),
        lambda s: s.lut[0].modify(mode=-1),
    ),
    ("unknown field", lambda s: s.lut.modify(bogus=1), lambda s: s.lut[0].modify(bogus=1)),
    ("mask with read-only bits", lambda s: s.lut.modify(0, 0xF000), lambda s: s.lut[0].modify(0, 0xF000)),
    ("modify without fields", lambda s: s.lut.modify(), lambda s: s.lut[0].modify()),
    ("non-integer field value", lambda s: s.lut.modify(mode=1.5), lambda s: s.lut[0].modify(mode=1.5)),
]


@pytest.mark.parametrize("name,operation,scalar", GUARD_CASES, ids=[case[0] for case in GUARD_CASES])
def test_view_operations_raise_the_scalar_errors_before_any_traffic(
    database: RegisterDatabase, name: str, operation: Callable[[Any], Any], scalar: Callable[[Any], Any]
) -> None:
    soc, bus = make(database, Bus(pattern=0xFFFF_FFFF))
    with pytest.raises(Exception) as expected:
        scalar(soc)
    with pytest.raises(type(expected.value)) as raised:
        operation(soc)
    if isinstance(expected.value, AccessError):
        assert isinstance(raised.value, AccessError)
        assert raised.value.access_mode == expected.value.access_mode
    assert bus.log == []


def test_read_guard_and_missing_master(database: RegisterDatabase) -> None:
    soc, bus = make(database)
    with no_side_effects():
        with pytest.raises(SideEffectError):
            soc.irq[0].read()
        with pytest.raises(SideEffectError):
            soc.irq[1:].read()
        with pytest.raises(SideEffectError):
            soc.irq.mask.read()
    assert bus.log == []
    detached = create(database)
    with pytest.raises(RuntimeError, match="No master"):
        detached.lut[0].read()
    for operation in (
        lambda: detached.lut.read(),
        lambda: detached.lut.write(1),
        lambda: detached.lut.mode.write(1),
    ):
        with pytest.raises(RuntimeError, match="No master"):
            operation()


def test_bad_values_and_element_kinds(database: RegisterDatabase) -> None:
    soc, bus = make(database)
    with pytest.raises(ValueError, match="broadcast"):
        soc.lut[0:2] = [1, 2, 3]
    with pytest.raises(ValueError, match="broadcast"):
        soc.grid[:, 1] = [1, 2]
    with pytest.raises(TypeError):
        soc.lut.write(np.array([1.5] * 8))
    with pytest.raises(TypeError):
        soc.lut.write("1")
    with pytest.raises(AttributeError, match="register elements"):
        soc.channel.read()
    with pytest.raises(AttributeError, match="register elements"):
        soc.banks.read()
    with pytest.raises(AttributeError, match="register elements"):
        soc.lut.mode.modify(x=1)
    with pytest.raises(AttributeError, match="register elements"):
        soc.channel.structured_read()
    with pytest.raises(AttributeError):
        soc.banks[1] = 5
    with pytest.raises(AttributeError, match="no member 'nope'"):
        _ = soc.lut.nope
    assert not hasattr(soc.lut, "nope")
    with pytest.raises(AttributeError):
        _ = soc.lut.mode.x
    assert bus.log == []
    # Mixed negative and above-int64 integers stay exact (NumPy would infer float64).
    soc.wide[:] = [-1, (1 << 64) - 1]
    assert [value for kind, _, value in bus.log if kind == "W"] == [(1 << 64) - 1] * 2


# ---------------------------------------------------------------------------
# Member projection, metadata and membership
# ---------------------------------------------------------------------------


def test_member_names_colliding_with_the_api_project_by_item(database: RegisterDatabase) -> None:
    soc, bus = make(database, Bus(pattern=0x0000_3412))
    assert soc.named.shape == (2,)
    assert soc.named["read"].read().tolist() == [0x12, 0x12]
    assert soc.named["shape"].read().tolist() == [0x34, 0x34]
    soc.named["shape"] = 7
    assert bus.memory == {0x3600: 0x0712, 0x3604: 0x0712}


def test_info_strides_and_membership(database: RegisterDatabase) -> None:
    soc, _ = make(database)
    info = soc.grid.info
    assert (info.path, info.address, info.shape, info.strides, info.kind) == (
        "views_soc.grid",
        0x200,
        (3, 4),
        (16, 4),
        "array",
    )
    reverse = soc.grid[::-1, 1::2].info
    assert (reverse.address, reverse.shape, reverse.strides) == (0x224, (3, 2), (-16, 8))
    assert soc.blk.regs.info.strides == (0x20, 12, 4)
    assert soc.lut[::2].stride == 8
    assert len(soc.cube) == 2 and len(soc.cube[1, 1:]) == 2
    assert [element.address for element in soc.lut[5:2:-1]] == [0x114, 0x110, 0x10C]
    assert 3 in soc.lut and 8 not in soc.lut and -1 not in soc.lut
    assert soc.lut[2] in soc.lut[::2] and soc.lut[3] not in soc.lut[::2]
    assert soc.channel[1].config in soc.channel.config
    assert soc.channel[1].stat not in soc.channel.config
    assert soc.blk[2].regs[1][0] in soc.blk[1:].regs[:, 1]
    assert soc.blk[2].regs[0][0] not in soc.blk[1:].regs[:, 1]
    assert repr(soc.lut[1:6:2]) == "<NodeArray views_soc.lut[1:6:2] shape=(3,)>"


def test_walk_kinds_skip_subtrees_without_matches(database: RegisterDatabase) -> None:
    soc, _ = make(database)
    expanded: list[str] = []
    elements = NodeArray._elements

    def recording(self: NodeArray) -> Iterator[Node]:
        expanded.append(self.path)
        return elements(self)

    with mock.patch.object(NodeArray, "_elements", recording):
        arrays = list(soc.walk(kind="array"))
        memories = [node.path for node in soc.walk(kind="mem")]
    assert [array.path for array in arrays] == [
        "views_soc.lut",
        "views_soc.grid",
        "views_soc.cube",
        "views_soc.half",
        "views_soc.channel",
        "views_soc.bytes",
        "views_soc.wide",
        "views_soc.banks",
        "views_soc.blk",
        *[f"views_soc.blk[{i}].regs" for i in range(4)],
        "views_soc.wo",
        "views_soc.ro",
        "views_soc.irq",
        "views_soc.wipe",
        "views_soc.womix",
        "views_soc.huge",
        "views_soc.named",
        "views_soc.rams",
        "views_soc.million",
    ]
    assert memories == ["views_soc.banks[0]", "views_soc.banks[1]", "views_soc.rams[0]", "views_soc.rams[1]"]
    # Only arrays whose elements can hold a match were expanded.
    assert expanded == ["views_soc.blk", "views_soc.banks", "views_soc.rams"]
    assert not soc._child_cache
    assert [node.path for node in soc.channel.walk(kind="reg")] == [
        node.path for node in soc.channel.walk(include_mem=False)
    ]
    assert [node.path for node in soc.lut[:2].walk(kind="field")] == [
        node.path for node in soc.lut[:2].walk(include_fields=True) if node.path.count(".") == 2
    ]
    with pytest.raises(ValueError, match="kind"):
        soc.walk(kind="regfile")


# ---------------------------------------------------------------------------
# Differential: a real native build of the same RDL
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def native_module(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    return build_generated_module(tmp_path_factory.mktemp("views_native"), PARITY_RDL, PARITY_SOC)


@pytest.fixture(scope="module")
def parity_database(tmp_path_factory: pytest.TempPathFactory) -> RegisterDatabase:
    return build_database(_compile(tmp_path_factory.mktemp("views_parity"), PARITY_RDL, PARITY_SOC))


def _pair(module: ModuleType, database: RegisterDatabase, pattern: int) -> tuple[Any, Bus, Any, Bus]:
    native_bus, data_bus = Bus(pattern=pattern), Bus(pattern=pattern)
    native = module.create()
    native.attach_master(module.CallbackMaster(native_bus.read, native_bus.write))
    return (
        native,
        native_bus,
        create(database, master=CallbackMaster(data_bus.read, data_bus.write)),
        data_bus,
    )


PATTERN = 0x5A5A_F00F_1234_8765

PARITY_READS: list[tuple[str, Callable[[Any], np.ndarray]]] = [
    ("lut", lambda s: s.lut.read()),
    ("lut[2:5]", lambda s: s.lut[2:5].read()),
    ("lut[::-2]", lambda s: s.lut[::-2].read()),
    ("lut[-3:]", lambda s: s.lut[-3:].read()),
    ("grid", lambda s: s.grid.read()),
    ("grid[1]", lambda s: s.grid[1].read()),
    ("grid[:, 1]", lambda s: s.grid[:, 1].read()),
    ("grid[::-1, ::2]", lambda s: s.grid[::-1, ::2].read()),
    ("cube[1, ::2, 1:]", lambda s: s.cube[1, ::2, 1:].read()),
    ("lut.mode", lambda s: s.lut.mode.read()),
    ("lut[1:6:2].data", lambda s: s.lut[1:6:2].data.read()),
    ("lut.en", lambda s: s.lut.en.read()),
    ("channel.config", lambda s: s.channel.config.read()),
    ("channel[1:3].config.enable", lambda s: s.channel[1:3].config.enable.read()),
    ("channel.stat", lambda s: s.channel.stat.read()),
    ("half", lambda s: s.half.read()),
    ("bytes", lambda s: s.bytes.read()),
    ("wide", lambda s: s.wide.read()),
]


@pytest.mark.integration
@pytest.mark.parametrize("name,operation", PARITY_READS, ids=[case[0] for case in PARITY_READS])
def test_native_parity_reads(
    native_module: ModuleType, parity_database: RegisterDatabase, name: str, operation: Callable[[Any], Any]
) -> None:
    native, native_bus, data, data_bus = _pair(native_module, parity_database, PATTERN)
    expected, actual = operation(native), operation(data)
    assert actual.shape == expected.shape
    assert actual.tolist() == expected.tolist()
    assert data_bus.log == native_bus.log


PARITY_WRITES: list[tuple[str, Callable[[Any], None]]] = [
    ("lut[:] = 7", lambda s: s.lut.__setitem__(slice(None), 7)),
    ("lut[1:3] = [5, 6]", lambda s: s.lut.__setitem__(slice(1, 3), [5, 6])),
    ("lut[::-3] = array", lambda s: s.lut.__setitem__(slice(None, None, -3), np.array([1, 2, 3]))),
    ("lut[2] = 9", lambda s: s.lut.__setitem__(2, 9)),
    ("grid[1] = [...]", lambda s: s.grid.__setitem__(1, [1, 2, 3, 4])),
    ("grid[:, 2] = [...]", lambda s: s.grid.__setitem__((slice(None), 2), [9, 8, 7])),
    ("channel[1:3].config.write", lambda s: s.channel[1:3].config.write(5)),
    ("wide[:] = max", lambda s: s.wide.__setitem__(slice(None), (1 << 64) - 1)),
    ("bytes[1:] = [...]", lambda s: s.bytes.__setitem__(slice(1, None), [1, 2, 3])),
    ("half[1, ::2] = 0xABC", lambda s: s.half.__setitem__((1, slice(None, None, 2)), 0xABC)),
]


@pytest.mark.integration
@pytest.mark.parametrize("name,operation", PARITY_WRITES, ids=[case[0] for case in PARITY_WRITES])
def test_native_parity_writes(
    native_module: ModuleType, parity_database: RegisterDatabase, name: str, operation: Callable[[Any], None]
) -> None:
    native, native_bus, data, data_bus = _pair(native_module, parity_database, PATTERN)
    operation(native)
    operation(data)
    assert data_bus.log == native_bus.log


def _traffic(log: list[tuple[str, int, int]]) -> tuple[set[int], dict[int, list[int]]]:
    """The set of addresses read and, per address, the values written."""
    written: dict[int, list[int]] = {}
    for kind, address, value in log:
        if kind == "W":
            written.setdefault(address, []).append(value)
    return {address for kind, address, _ in log if kind == "R"}, written


# Every case leaves bits to carry over, so both backends read before writing.
PARITY_RMW: list[tuple[str, Callable[[Any], None]]] = [
    ("lut[1:3].mode.write(2)", lambda s: s.lut[1:3].mode.write(2)),
    ("lut[1:3].mode.write([1, 2])", lambda s: s.lut[1:3].mode.write([1, 2])),
    ("lut[0:2].modify(mode=2)", lambda s: s.lut[0:2].modify(mode=2)),
    ("lut[::2].modify(done=1, mode=1)", lambda s: s.lut[::2].modify(done=1, mode=1)),
    ("lut[:2].data.write", lambda s: s.lut[:2].data.write(0xABCD)),
    ("lut[5:].en.write(1)", lambda s: s.lut[5:].en.write(1)),
    ("channel[1:3].config.lvl.write(3)", lambda s: s.channel[1:3].config.lvl.write(3)),
    ("channel[1:3].config.modify(enable=1)", lambda s: s.channel[1:3].config.modify(enable=1)),
]


@pytest.mark.integration
@pytest.mark.parametrize("name,operation", PARITY_RMW, ids=[case[0] for case in PARITY_RMW])
def test_native_parity_read_modify_writes(
    native_module: ModuleType, parity_database: RegisterDatabase, name: str, operation: Callable[[Any], None]
) -> None:
    # Native runs one read-modify-write per element while the view batches all
    # reads, then all writes: compare what was read and written, not the order.
    native, native_bus, data, data_bus = _pair(native_module, parity_database, PATTERN)
    operation(native)
    operation(data)
    assert _traffic(data_bus.log) == _traffic(native_bus.log)
    assert data_bus.memory == native_bus.memory


PARITY_ERRORS: list[tuple[str, Callable[[Any], Any]]] = [
    ("lut[8]", lambda s: s.lut[8]),
    ("lut[-9]", lambda s: s.lut[-9]),
    ("lut[1.0]", lambda s: s.lut[1.0]),
    ("grid[0, 0, 0]", lambda s: s.grid[0, 0, 0]),
    ("grid[3, 0]", lambda s: s.grid[3, 0]),
    ("lut[::0]", lambda s: s.lut[::0]),
    ("wrong length", lambda s: s.lut.__setitem__(slice(0, 2), [1, 2, 3])),
    ("wrong shape", lambda s: s.grid.__setitem__((slice(None), 1), [1, 2])),
    ("unknown field", lambda s: s.lut[0:2].modify(bogus=1)),
    ("unknown member", lambda s: s.lut.nonexistent.read()),
    ("container read", lambda s: s.channel.read()),
    ("field modify", lambda s: s.lut.mode.modify(en=1)),
    ("memory read", lambda s: s.banks.read()),
    ("memory assign", lambda s: s.banks.__setitem__(1, 5)),
]


@pytest.mark.integration
@pytest.mark.parametrize("name,operation", PARITY_ERRORS, ids=[case[0] for case in PARITY_ERRORS])
def test_native_parity_errors(
    native_module: ModuleType, parity_database: RegisterDatabase, name: str, operation: Callable[[Any], Any]
) -> None:
    native, native_bus, data, data_bus = _pair(native_module, parity_database, PATTERN)
    with pytest.raises(Exception) as expected:
        operation(native)
    with pytest.raises(type(expected.value)):
        operation(data)
    assert native_bus.log == data_bus.log == []


@pytest.mark.integration
def test_native_parity_metadata(native_module: ModuleType, parity_database: RegisterDatabase) -> None:
    native, _, data, _ = _pair(native_module, parity_database, PATTERN)
    native_arrays = {(a.info.path, a.shape) for a in native.walk(kind="array")}
    data_arrays = {(a.path, a.shape) for a in data.walk(kind="array")}
    assert data_arrays == native_arrays
    for name in ("lut", "grid", "cube", "half", "channel", "bytes", "wide", "banks"):
        n, d = getattr(native, name), getattr(data, name)
        assert (d.shape, len(d), d.stride) == (n.shape, len(n), n.stride)
        assert (d.info.path, d.info.address, d.info.shape, d.info.strides) == (
            n.info.path,
            n.info.address,
            n.info.shape,
            n.info.strides,
        )
    views: list[Callable[[Any], Any]] = [
        lambda s: s.lut[2:5],
        lambda s: s.grid[1],
        lambda s: s.cube[1],
        lambda s: s.lut[-1:],
    ]
    for view in views:
        n, d = view(native), view(data)
        assert (d.shape, d.info.address, d.info.strides) == (n.shape, n.info.address, n.info.strides)
    elements: list[Callable[[Any], Any]] = [
        lambda s: s.lut[2:5][0],
        lambda s: s.grid[1, 2],
        lambda s: s.grid[-1][-1],
        lambda s: s.cube[1][2][3],
        lambda s: s.channel[3].config,
    ]
    for element in elements:
        assert element(data).address == element(native).offset
    assert [e.address for e in data.lut[::3]] == [e.offset for e in native.lut[::3]]
    assert [e.address for e in data.grid[1]] == [e.offset for e in native.grid[1]]
    for item in (3, 8, -1):
        assert (item in data.lut) == (item in native.lut)
    assert (data.lut[2] in data.lut[::2], data.lut[3] in data.lut[::2]) == (
        native.lut[2] in native.lut[::2],
        native.lut[3] in native.lut[::2],
    )


@pytest.mark.integration
def test_native_parity_without_master(native_module: ModuleType, parity_database: RegisterDatabase) -> None:
    with pytest.raises(RuntimeError):
        native_module.create().lut.read()
    with pytest.raises(RuntimeError):
        create(parity_database).lut.read()
