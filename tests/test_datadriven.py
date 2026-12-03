"""Consumer-visible behavior of the build-free backend (no C++ toolchain)."""

from argparse import ArgumentParser
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pytest
from systemrdl import RDLCompiler
from systemrdl.node import RegNode, RootNode

from peakrdl_pybind11.datadriven import build_database, create, export_datadriven, load, load_database
from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.masters.base import AccessOp
from peakrdl_pybind11.runtime.errors import AccessError, NotSupportedError, SideEffectError
from peakrdl_pybind11.runtime.side_effects import no_side_effects
from peakrdl_pybind11.runtime.values import FieldValue, RegisterValue

REG = "reg r_t { field { sw=rw; hw=r; } lo[7:0]; field { sw=rw; hw=r; } hi[31:8]; };"


def compile_rdl(tmp_path: Path, text: str) -> RootNode:
    path = tmp_path / "top.rdl"
    path.write_text(text)
    compiler = RDLCompiler()
    compiler.compile_file(str(path))
    return compiler.elaborate()


@pytest.mark.parametrize(
    "body",
    [
        "rf_t first @ 0x100; rf_t second @ 0x200;",
        "rf_t blk[4] @ 0x100 += 0x40;",
        "rf_t a[2] @ 0x100 += 0x40; rf_t b[3] @ 0x400 += 0x80;",
        "rf_t blk[2][3] @ 0x100 += 0x40;",
    ],
)
def test_addresses_paths_walk_and_find(tmp_path: Path, body: str) -> None:
    root = compile_rdl(
        tmp_path, REG + "regfile rf_t { r_t regs[2][3] @ 0x4 += 4; };" + "addrmap top {" + body + "};"
    )
    golden = {
        node.get_path(): node.absolute_address
        for node in root.top.descendants(unroll=True)
        if isinstance(node, RegNode)
    }
    db_path = export_datadriven(root, tmp_path / "db")
    soc = load(db_path.parent, master=MockMaster())
    actual = {reg.path: reg.address for reg in soc.walk()}
    assert actual == golden
    for path, address in golden.items():
        reg = soc.find(address)
        assert reg.path == path
        assert reg.address == address
        assert soc.find(address + 3) is reg
    assert soc.find(0xFFFFFFFF) is None
    assert soc.find(0) is None
    assert soc.database.register_count == len(golden)


def test_multidimensional_navigation_is_lazy_and_cached(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        REG + "regfile rf_t { r_t regs[2][3] @ 0x4 += 4; };addrmap top { rf_t blk[2][3] @ 0x100 += 0x40; };",
    )
    soc = create(build_database(root))
    assert not soc._child_cache
    reg = soc.blk[1, 2].regs[1, 2]
    assert reg is soc.blk[1][2].regs[1][2]
    assert reg is soc.blk[-1][-1].regs[-1][-1]
    assert reg.path == "top.blk[1][2].regs[1][2]"
    assert (
        reg.address
        == root.top.get_child_by_name("blk").get_child_by_name("regs").raw_address_offset
        + 0x100
        + 5 * 0x40
        + 5 * 4
    )
    with pytest.raises(IndexError):
        soc.blk[2]
    with pytest.raises(IndexError):
        soc.blk[0, 1, 2]
    with pytest.raises(RuntimeError, match="No master"):
        reg.read()
    soc.attach_master(MockMaster())
    reg.write(7)
    assert reg.read(raw=True) == 7


def test_values_and_field_read_modify_write(tmp_path: Path) -> None:
    root = compile_rdl(tmp_path, REG + "addrmap top { r_t ctrl @ 0x10; };")
    master = MockMaster()
    soc = create(build_database(root), master=master)
    soc.ctrl.write(0x12345678)
    assert isinstance(soc.ctrl.read(), RegisterValue)
    assert isinstance(soc.ctrl.lo.read(), FieldValue)
    assert soc.ctrl.read().hi == 0x123456
    assert soc.ctrl.lo.read().register_path == "top.ctrl"
    soc.ctrl.lo.write(0xAB)
    assert master.memory[0x10] == 0x123456AB
    soc.ctrl.modify(hi=0x654321)
    assert master.memory[0x10] == 0x654321AB
    soc.ctrl.modify(0xCD, 0xFF)
    assert master.memory[0x10] == 0x654321CD
    soc.ctrl.write(FieldValue(0x21, lsb=0, width=8))
    assert master.memory[0x10] == 0x65432121
    for invalid in (-1, 256):
        with pytest.raises(ValueError):
            soc.ctrl.lo.write(invalid)
    with pytest.raises(AttributeError):
        soc.ctrl.modify(typo=1)


def test_access_modes_and_bulk_gates(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        addrmap top {
            reg { field { sw=r; hw=w; } v[31:0]; } ro;
            reg { field { sw=w; hw=r; } v[31:0]; } wo;
            reg { field { sw=rw; hw=r; } v[31:0]; } readwrite;
            reg { field { sw=r; hw=w; } ro[7:0]; field {sw=rw;hw=r;} normal[31:8]; } mixed;
        };
    """,
    )
    master = MockMaster()
    soc = create(build_database(root), master=master)
    for operation in (
        lambda: soc.ro.write(1),
        lambda: soc.ro.v.write(1),
        lambda: soc.wo.read(),
        lambda: soc.wo.v.read(raw=True),
        lambda: soc.mixed.ro.write(1),
        lambda: soc.mixed.modify(ro=1),
        lambda: soc.mixed.modify(1, 1),
        lambda: soc.read_many([4]),
        lambda: soc.write_many([0], [1]),
    ):
        with pytest.raises(AccessError):
            operation()
    assert not master.memory
    soc.wo.v.write(17)  # Complete write-only field does not need an unsafe read.
    assert master.memory[4] == 17
    assert np.array_equal(soc.snapshot_addresses(), [0, 8, 12])
    with pytest.raises(KeyError):
        soc.read_many([1])


class RecordingMaster(MockMaster):
    def __init__(self) -> None:
        super().__init__()
        self.reads = []
        self.writes = []
        self.batches = []

    def read(self, address: int, width: int) -> int:
        self.reads.append((address, width))
        return super().read(address, width)

    def write(self, address: int, value: int, width: int) -> None:
        self.writes.append((address, value, width))
        super().write(address, value, width)

    def read_many(self, ops: Sequence[AccessOp]) -> list[int]:
        self.batches.append(tuple(op.address for op in ops))
        return super().read_many(ops)


def test_special_write_neutral_masks_and_destructive_read_safety(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        addrmap top {
            reg {
                field { sw=rw; hw=w; onwrite=woclr; } clear[7:0];
                field { sw=rw; hw=w; onwrite=wzc; } zero_clear[15:8];
                field { sw=rw; hw=r; } normal[31:16];
            } mixed;
            reg {
                field { sw=rw; hw=w; onread=rclr; } status[7:0];
                field { sw=rw; hw=r; } control[31:8];
            } destructive;
            reg { field { sw=w; hw=r; } a[7:0]; field { sw=w; hw=r; } b[31:8]; } wo;
            reg {
                field { sw=rw; hw=w; onwrite=wset; } effect[7:0];
                field { sw=rw; hw=r; } normal[31:8];
            } no_neutral;
        };
    """,
    )
    master = RecordingMaster()
    soc = create(build_database(root), master=master)
    master.memory[0] = 0x12345678
    soc.mixed.clear.write(3)
    assert master.writes[-1] == (0, 0x1234FF03, 4)
    soc.mixed.normal.write(0xBEEF)
    assert master.writes[-1] == (0, 0xBEEFFF00, 4)
    assert soc.destructive.status.read(raw=True) == 0
    before = len(master.reads), len(master.writes)
    with pytest.raises(SideEffectError):
        soc.destructive.status.write(1)
    with pytest.raises(SideEffectError):
        soc.destructive.control.write(1)
    with pytest.raises(AccessError):
        soc.wo.a.write(1)
    with pytest.raises(SideEffectError):
        soc.no_neutral.normal.write(1)
    with no_side_effects():
        with pytest.raises(SideEffectError):
            soc.destructive.read()
        with pytest.raises(SideEffectError):
            soc.destructive.control.read()  # Register read also touches the rclr field.
        with pytest.raises(SideEffectError):
            soc.snapshot()
    assert (len(master.reads), len(master.writes)) == before
    with pytest.raises(NotSupportedError):
        soc.destructive.peek()


def test_bulk_snapshot_matches_individual_reads(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path, REG + "regfile rf_t { r_t regs[3]; };addrmap top { rf_t blk[2][3] @ 0x100 += 0x20; };"
    )
    master = RecordingMaster()
    soc = load(export_datadriven(root, tmp_path / "db"), master=master)
    registers = list(soc.walk())
    for index, reg in enumerate(registers):
        reg.write(index * 17)
    assert np.array_equal(soc.snapshot(batch_size=5), [int(reg.read()) for reg in registers])
    addresses = np.array(
        [[registers[8].address, registers[0].address], [registers[-1].address, registers[8].address]],
        dtype=np.uint64,
    )
    assert np.array_equal(soc.read_many(addresses, batch_size=2), [[136, 0], [289, 136]])
    assert all(len(batch) <= 5 for batch in master.batches)
    soc.write_many(addresses, [[8, 9], [10, 11]], batch_size=2)
    assert np.array_equal(soc.read_many(addresses), [[11, 9], [10, 11]])
    assert soc.read_many([]).shape == (0,)
    with pytest.raises(ValueError):
        soc.read_many([-1])
    with pytest.raises(ValueError):
        soc.read_many([1.5])
    with pytest.raises(ValueError):
        soc.write_many([0], [1, 2])
    with pytest.raises(ValueError):
        soc.snapshot(batch_size=0)


def test_structural_dedup_overrides_and_compact_million_array(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        reg first_t { field {sw=rw;hw=r;} v[31:0]; };
        reg second_t { field {sw=rw;hw=r;} v[31:0]; };
        addrmap top {
            first_t million[1048576] @ 0;
            second_t same @ 0x400000;
            first_t different @ 0x400004;
            different.v->sw = r;
        };
    """,
    )
    db = build_database(root)
    assert db.register_count == 1048578
    assert len(db.types) == 5  # root + two register/field layouts, not a million instances.
    assert len(db.edges) == 5
    path = db.save(tmp_path / "db")
    assert path.stat().st_size < 10_000
    assert db.table_bytes < 1000
    loaded = load_database(path)
    soc = create(loaded, master=MockMaster())
    assert soc.million[1048575].address == 0x3FFFFC
    assert soc.same._type is soc.million[0]._type
    with pytest.raises(AccessError):
        soc.different.write(3)
    list(soc.million._element(0, cache=False).walk())
    assert len(soc.million._cache) == 2


def test_walk_does_not_cache_all_elements_and_name_collisions(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        addrmap top {
            reg { field {sw=rw;hw=r;} read[31:0]; } regs[100];
        };
    """,
    )
    soc = create(build_database(root), master=MockMaster())
    for index, reg in enumerate(soc.walk()):
        reg["read"].write(index)
        assert reg["read"].read(raw=True) == index
    assert not soc._child_cache
    assert soc.regs._cache == {}


def test_encode_persistence_and_wide_bulk_values(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        enum mode_t { OFF=0; ON=1; };
        addrmap top {
            reg {
                regwidth=128; accesswidth=64;
                field {sw=rw;hw=r;encode=mode_t;} mode[7:0];
                field {sw=rw;hw=r;} data[127:8];
            } wide;
        };
    """,
    )
    soc = load(export_datadriven(root, tmp_path / "db"), master=MockMaster())
    soc.wide.write((1 << 120) | 1)
    assert soc.wide.mode.read().decoded().name == "ON"
    values = soc.snapshot()
    assert values.dtype == object
    assert values[0] == (1 << 120) | 1


def test_nested_dynamic_override_keeps_distinct_layout(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        REG
        + """
        regfile rf_t { r_t ctrl; };
        addrmap top {
            rf_t normal[3];
            rf_t changed;
            changed.ctrl.lo->sw = r;
        };
    """,
    )
    soc = load(export_datadriven(root, tmp_path / "db"), master=MockMaster())
    soc.normal[2].ctrl.lo.write(31)
    assert soc.normal[2].ctrl.lo.read(raw=True) == 31
    with pytest.raises(AccessError):
        soc.changed.ctrl.lo.write(31)
    soc.changed.ctrl.hi.write(17)
    assert soc.changed.ctrl.hi.read(raw=True) == 17


def test_cli_data_export_can_load_without_native_artifacts(tmp_path: Path) -> None:
    from peakrdl_pybind11.__peakrdl__ import Exporter

    root = compile_rdl(tmp_path, REG + "addrmap top { r_t ctrl; };")
    plugin = Exporter.__new__(Exporter)
    parser = ArgumentParser()
    parser.add_argument("-o", "--output")
    plugin.add_exporter_arguments(parser)
    out = tmp_path / "db"
    options = parser.parse_args(["--backend", "data", "-o", str(out)])
    plugin.do_export(root.top, options)
    assert sorted(path.name for path in out.iterdir()) == ["registers.npz"]
    soc = load(out, master=MockMaster())
    soc.ctrl.lo.write(19)
    assert soc.ctrl.lo.read(raw=True) == 19


def test_lexical_parameter_types_do_not_share_field_layouts(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        regfile rf_t #(longint WIDTH=8) {
            reg local_t { field {sw=rw;hw=r;} value[WIDTH-1:0]; };
            local_t ctrl;
        };
        addrmap top { rf_t #(.WIDTH(8)) small; rf_t #(.WIDTH(16)) large; };
    """,
    )
    soc = load(export_datadriven(root, tmp_path / "db"), master=MockMaster())
    assert soc.small.ctrl.value.width == 8
    assert soc.large.ctrl.value.width == 16
    soc.large.ctrl.value.write(0x1234)
    assert soc.large.ctrl.value.read(raw=True) == 0x1234
    with pytest.raises(ValueError):
        soc.small.ctrl.value.write(0x1234)


@pytest.mark.parametrize("shape", ["flat", "arrayed", "replicated"])
@pytest.mark.parametrize("n", [1, 65, 1025])
def test_benchmark_shapes_preserve_exact_register_count(tmp_path: Path, shape: str, n: int) -> None:
    from benchmarks.scaling import make_rdl

    text, expression = make_rdl(shape, n)
    db = build_database(compile_rdl(tmp_path, text))
    assert db.register_count == n
    soc = create(db)
    address = eval(expression, {"s": soc}).address
    assert address % 4 == 0 and 0 <= address < n * 4
    if n % 64 == 0:
        assert address == (n - 1) * 4  # no tail: probe is the last register
