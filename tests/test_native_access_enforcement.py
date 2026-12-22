"""Software access is enforced before I/O on real native and data maps (issue #187)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.datadriven.database import RegisterDatabase
from peakrdl_pybind11.masters import CallbackMaster
from peakrdl_pybind11.runtime.errors import AccessError, SideEffectError
from peakrdl_pybind11.runtime.values import FieldValue
from tests._generated_build import build_generated_module

RDL = """
addrmap access187_soc {
    reg { field { sw=r; hw=w; } val[31:0]; } ro_scalar @ 0x200;
    reg { field { sw=rw; hw=r; } en[0:0] = 0; field { sw=r; hw=w; } st[7:4]; } mix @ 0x204;
    reg { field { sw=w; hw=r; } val[31:0]; } wo_scalar @ 0x208;
    reg { field { sw=rw; hw=r; } lo[15:0]; field { sw=w; hw=r; } hi[31:16]; } split @ 0x210;
    reg { field { sw=w; hw=r; } lo[15:0]; field { sw=w; hw=r; } hi[31:16]; } wo_split @ 0x214;
    reg { field { sw=r; hw=w; } val[31:0]; } ro[4] @ 0x220;
    reg { field { sw=w; hw=r; } val[31:0]; } wo[4] @ 0x240;
    reg { field { sw=rw; hw=r; } val[31:0]; } reg_rw @ 0x260;
    reg { field { sw=rw; hw=r; } en[0:0]; field { sw=r; hw=w; } st[7:4]; } mixes[4] @ 0x280;
    reg { field { sw=w; hw=r; } cmd[3:0]; } wo_partial @ 0x2a0;
    reg {
        field { sw=rw; hw=w; onread=rclr; } status[0:0];
        field { sw=rw; hw=r; } other[1:1];
    } destructive @ 0x2a4;
    reg {
        field { sw=rw; hw=w; onwrite=wclr; } status[0:0];
        field { sw=rw; hw=r; } other[1:1];
    } no_neutral @ 0x2a8;
    reg {
        field { sw=rw; hw=r; } software_access[0:0];
        field { sw=rw; hw=r; } _check_modify[1:1];
    } hooks @ 0x2ac;
};
"""


class RecordingBus:
    def __init__(self) -> None:
        self.memory: dict[int, int] = {}
        self.log: list[tuple[str, int, int]] = []

    def read(self, address: int, width: int) -> int:
        value = self.memory.get(address, 0)
        self.log.append(("R", address, value))
        return value

    def write(self, address: int, value: int, width: int) -> None:
        self.log.append(("W", address, value))
        self.memory[address] = value


@pytest.fixture(scope="module")
def native_module(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    return build_generated_module(tmp_path_factory.mktemp("native_access187"), RDL, "access187_soc")


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> RegisterDatabase:
    source = tmp_path_factory.mktemp("data_access187") / "map.rdl"
    source.write_text(RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    return build_database(compiler.elaborate())


@pytest.fixture(params=["native", "data"])
def soc_bus(request: pytest.FixtureRequest) -> tuple[Any, RecordingBus]:
    bus = RecordingBus()
    if request.param == "native":
        module = request.getfixturevalue("native_module")
        soc = module.create()
        soc.attach_master(module.CallbackMaster(bus.read, bus.write))
    else:
        soc = create(request.getfixturevalue("database"), master=CallbackMaster(bus.read, bus.write))
    return soc, bus


# Each refusal is checked on a fresh SoC and bus: even an implicit RMW read
# would be a consumer-visible bug, not just an unexpectedly permitted write.
REFUSED: list[tuple[str, Callable[[Any], Any]]] = [
    ("ro.write", lambda s: s.ro_scalar.write(3)),
    ("ro.write.raw", lambda s: s.ro_scalar.write(3, raw=True)),
    ("wo.read", lambda s: s.wo_scalar.read()),
    ("wo.read.raw", lambda s: s.wo_scalar.read(raw=True)),
    ("wo.peek", lambda s: s.wo_scalar.peek()),
    ("ro.field.write", lambda s: s.ro_scalar.val.write(3)),
    ("ro.field.write.raw", lambda s: s.ro_scalar.val.write(3, raw=True)),
    ("wo.field.read", lambda s: s.wo_scalar.val.read()),
    ("wo.field.read.raw", lambda s: s.wo_scalar.val.read(raw=True)),
    ("wo.field.peek", lambda s: s.wo_scalar.val.peek()),
    ("mixed.ro.write", lambda s: s.mix.st.write(1)),
    ("mixed.ro.write.raw", lambda s: s.mix.st.write(1, raw=True)),
    ("mixed.ro.modify", lambda s: s.mix.modify(st=1)),
    ("mixed.ro.write_fields", lambda s: s.mix.write_fields(en=1, st=1)),
    ("mixed.ro.mask", lambda s: s.mix.modify(0x10, 0x10)),
    ("mixed.reserved.mask", lambda s: s.mix.modify(2, 2)),
    ("mixed.negative.mask", lambda s: s.mix.modify(-1, -1)),
    ("mixed.fieldvalue", lambda s: s.mix.write(FieldValue(1, lsb=4, width=4))),
    ("ro.modify", lambda s: s.ro_scalar.modify(val=1)),
    ("ro.modify.mask", lambda s: s.ro_scalar.modify(1, 1)),
    ("ro.write_fields", lambda s: s.ro_scalar.write_fields(val=1)),
    ("ro.empty.write_fields", lambda s: s.ro_scalar.write_fields()),
    ("preserve.wo.field", lambda s: s.split.lo.write(1)),
    ("preserve.wo.modify", lambda s: s.split.modify(lo=1)),
    ("preserve.wo.write_fields", lambda s: s.split.write_fields(lo=1)),
    ("preserve.wo.mask", lambda s: s.split.modify(1, 0xFFFF)),
    ("preserve.wo.only", lambda s: s.wo_split.lo.write(1)),
    ("array.ro.write", lambda s: s.ro.write(3)),
    ("array.ro.setitem", lambda s: s.ro.__setitem__(slice(None), 3)),
    ("array.ro.index", lambda s: s.ro.__setitem__(1, 3)),
    ("array.ro.slice", lambda s: s.ro[::2].__setitem__(slice(None), 3)),
    ("array.wo.read", lambda s: s.wo.read()),
    ("array.wo.slice.read", lambda s: s.wo[::2].read()),
    ("array.wo.structured_read", lambda s: s.wo.structured_read()),
    ("array.ro.modify", lambda s: s.ro.modify(val=1)),
    ("array.ro.modify.mask", lambda s: s.ro.modify(1, 1)),
    ("array.ro.field.write", lambda s: s.ro.val.write(1)),
    ("array.wo.field.read", lambda s: s.wo.val.read()),
    ("array.mixed.ro.write", lambda s: s.mixes.st.write(1)),
    ("array.mixed.ro.modify", lambda s: s.mixes.modify(en=1, st=1)),
    ("array.mixed.ro.mask", lambda s: s.mixes.modify(0x10, 0x10)),
    ("empty.ro.write", lambda s: s.ro[:0].write(1)),
    ("empty.wo.read", lambda s: s.wo[:0].read()),
    ("empty.ro.modify", lambda s: s.ro[:0].modify(val=1)),
    ("empty.ro.field.write", lambda s: s.ro[:0].val.write(1)),
    ("empty.wo.field.read", lambda s: s.wo[:0].val.read()),
    ("empty.wo.structured_read", lambda s: s.wo[:0].structured_read()),
    ("empty.mixed.ro.modify", lambda s: s.mixes[:0].modify(st=1)),
    ("empty.mixed.ro.mask", lambda s: s.mixes[:0].modify(0x10, 0x10)),
]


@pytest.mark.integration
@pytest.mark.parametrize("name,operation", REFUSED, ids=[case[0] for case in REFUSED])
def test_refused_access_has_no_bus_traffic(
    soc_bus: tuple[Any, RecordingBus], name: str, operation: Callable[[Any], Any]
) -> None:
    soc, bus = soc_bus
    with pytest.raises(AccessError):
        operation(soc)
    assert bus.log == []


LEGAL: list[tuple[str, int, int, Callable[[Any], Any], list[tuple[str, int, int]]]] = [
    ("ro.read", 0x200, 0x12345678, lambda s: s.ro_scalar.read(), [("R", 0x200, 0x12345678)]),
    ("mixed.ro.read", 0x204, 0xA0, lambda s: s.mix.st.read(), [("R", 0x204, 0xA0)]),
    ("mixed.word.write", 0x204, 0, lambda s: s.mix.write(0xDEADBEEF), [("W", 0x204, 0xDEADBEEF)]),
    ("wo.write", 0x208, 0, lambda s: s.wo_scalar.write(3), [("W", 0x208, 3)]),
    ("wo.field.write", 0x208, 99, lambda s: s.wo_scalar.val.write(3), [("W", 0x208, 3)]),
    ("wo.modify", 0x208, 99, lambda s: s.wo_scalar.modify(val=3), [("W", 0x208, 3)]),
    ("wo.write_fields", 0x208, 99, lambda s: s.wo_scalar.write_fields(val=3), [("W", 0x208, 3)]),
    ("wo.partial.field", 0x2A0, 99, lambda s: s.wo_partial.cmd.write(3), [("W", 0x2A0, 3)]),
    (
        "wo.fieldvalue",
        0x208,
        99,
        lambda s: s.wo_scalar.write(FieldValue(3, lsb=0, width=32)),
        [("W", 0x208, 3)],
    ),
    (
        "mixed.rmw",
        0x204,
        0x800000A0,
        lambda s: s.mix.modify(en=1),
        [("R", 0x204, 0x800000A0), ("W", 0x204, 0x800000A1)],
    ),
    (
        "mixed.wo.rmw",
        0x210,
        0xDEAD1234,
        lambda s: s.split.hi.write(3),
        [("R", 0x210, 0xDEAD1234), ("W", 0x210, 0x31234)],
    ),
    ("mixed.full.rmw", 0x210, 0xDEAD1234, lambda s: s.split.modify(lo=2, hi=3), [("W", 0x210, 0x30002)]),
    ("wo.full.rmw", 0x214, 0xDEAD1234, lambda s: s.wo_split.modify(lo=2, hi=3), [("W", 0x214, 0x30002)]),
    ("full.negative.rmw", 0x260, 0, lambda s: s.reg_rw.modify(-1, -1), [("W", 0x260, 0xFFFFFFFF)]),
    (
        "destructive.all.named",
        0x2A4,
        0xFFFFFFFF,
        lambda s: s.destructive.modify(status=0, other=1),
        [("W", 0x2A4, 2)],
    ),
]


@pytest.mark.integration
@pytest.mark.parametrize("name,address,before,operation,expected", LEGAL, ids=[case[0] for case in LEGAL])
def test_legal_access_preserves_bus_semantics(
    soc_bus: tuple[Any, RecordingBus],
    name: str,
    address: int,
    before: int,
    operation: Callable[[Any], Any],
    expected: list[tuple[str, int, int]],
) -> None:
    soc, bus = soc_bus
    bus.memory[address] = before
    operation(soc)
    assert bus.log == expected


@pytest.mark.integration
def test_legal_array_access(soc_bus: tuple[Any, RecordingBus]) -> None:
    soc, bus = soc_bus
    for i in range(4):
        bus.memory[0x220 + 4 * i] = i + 1
        bus.memory[0x280 + 4 * i] = 0xA0 + i * 0x100
    assert soc.ro.read().tolist() == [1, 2, 3, 4]
    soc.wo[:] = 3
    assert [bus.memory[0x240 + 4 * i] for i in range(4)] == [3] * 4
    bus.log.clear()
    soc.mixes.modify(en=1)
    assert [bus.memory[0x280 + 4 * i] for i in range(4)] == [0xA1 + i * 0x100 for i in range(4)]
    assert len([entry for entry in bus.log if entry[0] == "R"]) == 4
    assert len([entry for entry in bus.log if entry[0] == "W"]) == 4


@pytest.mark.integration
@pytest.mark.parametrize("register", ["destructive", "no_neutral"])
def test_refused_rmw_side_effect_has_no_bus_traffic(soc_bus: tuple[Any, RecordingBus], register: str) -> None:
    soc, bus = soc_bus
    with pytest.raises(SideEffectError):
        getattr(soc, register).modify(other=1)
    assert bus.log == []


@pytest.mark.integration
@pytest.mark.parametrize("write", [False, True], ids=["read-many", "write-many"])
def test_bulk_master_cannot_bypass_access(soc_bus: tuple[Any, RecordingBus], write: bool) -> None:
    soc, bus = soc_bus
    view = soc.ro if write else soc.wo
    for element in view:
        element._master = CallbackMaster(bus.read, bus.write)
    with pytest.raises(AccessError):
        if write:
            view[:] = 3
        else:
            view.read()
    assert bus.log == []


@pytest.mark.integration
@pytest.mark.parametrize("field", [False, True], ids=["register", "field"])
def test_native_peek_cannot_bypass_access(native_module: ModuleType, field: bool) -> None:
    soc, bus = native_module.create(), RecordingBus()
    soc.attach_master(native_module.CallbackMaster(bus.read, bus.write))
    target = soc.wo_scalar.val if field else soc.wo_scalar

    class PeekMaster:
        can_peek = True

        def peek(self, address: int, width: int) -> int:
            return bus.read(address, width)

    target._master = PeekMaster()
    with pytest.raises(AccessError):
        target.peek()
    assert bus.log == []


@pytest.mark.integration
@pytest.mark.parametrize("context", ["ro", "ro-write-only", "wo"])
def test_native_refused_context_has_no_bus_traffic(native_module: ModuleType, context: str) -> None:
    soc, bus = native_module.create(), RecordingBus()
    soc.attach_master(native_module.CallbackMaster(bus.read, bus.write))
    target = soc.wo_scalar if context == "wo" else soc.ro_scalar
    if context == "ro-write-only":
        target = target.write_only()
    with pytest.raises(AccessError):
        target.__enter__()
    assert bus.log == []


@pytest.mark.integration
def test_split_bindings_enforce_access(tmp_path: Path) -> None:
    module = build_generated_module(
        tmp_path,
        """
        addrmap access187_split_soc {
            reg { field { sw=r; hw=w; } val[31:0]; } ro;
            reg { field { sw=w; hw=r; } val[31:0]; } wo;
        };
        """,
        "access187_split_soc",
        split_bindings=1,
    )
    soc, bus = module.create(), RecordingBus()
    soc.attach_master(module.CallbackMaster(bus.read, bus.write))
    with pytest.raises(AccessError):
        soc.ro.write(3)
    with pytest.raises(AccessError):
        soc.wo.read()
    assert bus.log == []
