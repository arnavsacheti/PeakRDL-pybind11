"""Consumer-visible behavior of the build-free backend (no C++ toolchain)."""

from argparse import ArgumentParser
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pytest
from systemrdl import RDLCompiler
from systemrdl.node import MemNode, RegNode, RootNode

from peakrdl_pybind11.datadriven import (
    Memory,
    Node,
    RegisterDatabase,
    build_database,
    create,
    export_datadriven,
    load,
    load_database,
)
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


class ReadWriteOnlyMaster:
    """A master with no ``peek`` seam, like a generated module's own masters."""

    def __init__(self) -> None:
        self.memory: dict[int, int] = {}
        self.reads = 0

    def read(self, address: int, width: int) -> int:
        self.reads += 1
        return self.memory.get(address, 0)

    def write(self, address: int, value: int, width: int) -> None:
        self.memory[address] = value


def test_peek_reads_through_masters_without_a_peek_seam(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        REG + "addrmap top { r_t plain @ 0x0; reg { field { sw=r; hw=w; onread=rclr; } st[7:0]; } destructive @ 0x4; };",
    )
    master = ReadWriteOnlyMaster()
    soc = create(build_database(root), master=master)  # type: ignore[arg-type]
    master.memory[0] = 0x1234
    value = soc.plain.peek()
    assert isinstance(value, RegisterValue) and value == 0x1234
    assert soc.plain.hi.peek(raw=True) == 0x12
    # A plain read is only a faithful peek without read side effects.
    before = master.reads
    with pytest.raises(NotSupportedError):
        soc.destructive.peek()
    with pytest.raises(NotSupportedError):
        soc.destructive.st.peek()
    assert master.reads == before


def test_modify_reads_only_when_safe_and_something_is_carried_over(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        addrmap top {
            reg {
                field { sw=r; hw=w; onread=rclr; } status[7:0];
                field { sw=rw; hw=w; onwrite=woclr; } flag[8:8];
            } irq;
            reg { field { sw=w; hw=r; } cmd[7:0]; } wo;
            reg { field { sw=rw; hw=r; } v[31:0]; } full;
            reg {
                field { sw=rw; hw=w; onwrite=woclr; } a[0:0];
                field { sw=rw; hw=w; onwrite=woclr; } b[1:1];
            } flags;
        };
    """,
    )
    master = RecordingMaster()
    soc = create(build_database(root), master=master)
    for address in (0, 4, 8, 12):
        master.memory[address] = 0x80000003

    # Only read-only and undescribed bits are left over, and reading would
    # clear ``status``: write without reading instead of refusing.
    soc.irq.flag.write(1)
    # A register software cannot read is never read.
    soc.wo.cmd.write(0x17)
    # Every bit is named: nothing to carry over, so no read.
    soc.full.v.write(5)
    assert master.reads == []
    assert master.writes == [(0, 0x100, 4), (4, 0x17, 4), (8, 5, 4)]

    # Undescribed bit 31 is carried over; the other pending flag is left alone.
    soc.flags.a.write(1)
    assert master.reads == [(12, 4)]
    assert master.writes[-1] == (12, 0x80000001, 4)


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


@pytest.mark.parametrize("width", [8, 12, 16, 24, 32, 64, 128])
def test_memory_words_ranges_and_geometry(tmp_path: Path, width: int) -> None:
    root = compile_rdl(
        tmp_path,
        f"""
        addrmap top {{
            external mem {{ memwidth={width}; mementries=8; sw=rw; }} ram @ 0x100;
        }};
    """,
    )
    master = RecordingMaster()
    soc = load(export_datadriven(root, tmp_path / "db"), master=master)
    ram = soc.ram
    golden = root.top.get_child_by_name("ram")
    assert isinstance(ram, Memory)
    assert (ram.address, ram.size, ram.entries, ram.width, len(ram)) == (
        golden.absolute_address,
        golden.size,
        8,
        width,
        8,
    )
    stride = golden.size // 8
    maximum = (1 << width) - 1
    ram[0] = maximum
    ram[-1] = 17
    assert ram[0] == maximum
    assert ram[-1] == 17
    assert master.writes[-1] == (0x100 + 7 * stride, 17, (width + 7) // 8)
    values = np.array([maximum, 1, 2, 3, 4, 5, 6, 17], dtype=object if width > 64 else np.uint64)
    ram.write(values, batch_size=3)
    assert np.array_equal(ram.read(batch_size=3), values)
    assert np.array_equal(ram[1:4], [1, 2, 3])
    ram[1:4] = [11, 12, 13]
    ram[-2:] = 9
    assert np.array_equal(ram.read(1, 3), [11, 12, 13])
    assert np.array_equal(ram[-2:], [9, 9])
    assert np.array_equal(ram.read_block(1, 2), [11, 12])
    ram.write_block(2, [22, 23])
    assert np.array_equal(ram[2:4], [22, 23])
    assert ram[:].dtype == (
        np.dtype(object) if width > 64 else np.dtype(f"u{next(b for b in (1, 2, 4, 8) if 8 * b >= width)}")
    )
    assert ram[100:200].shape == (0,)
    ram[0:0] = []
    assert soc.find(0x100 + 7 * stride) is ram


def test_memory_batches_validate_before_io(tmp_path: Path) -> None:
    root = compile_rdl(tmp_path, "addrmap top { external mem {memwidth=32; mementries=10; sw=rw;} ram; };")

    class BatchRecorder(RecordingMaster):
        def __init__(self) -> None:
            super().__init__()
            self.write_batches: list[tuple[tuple[int, int, int], ...]] = []

        def write_many(self, ops: Sequence[AccessOp]) -> None:
            self.write_batches.append(tuple((op.address, op.value, op.width) for op in ops))
            super().write_many(ops)

    master = BatchRecorder()
    ram = create(build_database(root), master=master).ram
    ram.write(np.arange(10, dtype=np.uint32), batch_size=4)
    assert [len(batch) for batch in master.write_batches] == [4, 4, 2]
    assert master.write_batches[0] == ((0, 0, 4), (4, 1, 4), (8, 2, 4), (12, 3, 4))
    assert np.array_equal(ram.read(batch_size=4), np.arange(10))
    assert master.batches == [(0, 4, 8, 12), (16, 20, 24, 28), (32, 36)]
    master.reads.clear()
    master.batches.clear()
    master.writes.clear()
    master.write_batches.clear()
    for operation, error in [
        (lambda: ram[10], IndexError),
        (lambda: ram[-11], IndexError),
        (lambda: ram.read(-1, 2), IndexError),
        (lambda: ram.read(9, 2), IndexError),
        (lambda: ram.write([1, 2], 9), IndexError),
        (lambda: ram.write([1, 2], count=3), ValueError),
        (lambda: ram.write([1, 2, 1 << 32], batch_size=2), ValueError),
        (lambda: ram.write([-1]), ValueError),
        (lambda: ram.write([1.5]), TypeError),
        (lambda: ram.write([[1, 2]]), ValueError),
        (lambda: ram.read(batch_size=0), ValueError),
        (lambda: ram.write([1], batch_size=0), ValueError),
        (lambda: ram[::2], ValueError),
    ]:
        with pytest.raises(error):
            operation()
    assert master.reads == master.batches == master.writes == master.write_batches == []
    assert np.array_equal(ram.read(10, 0), [])


@pytest.mark.parametrize("sw,readable,writable", [("r", True, False), ("w", False, True), ("rw", True, True)])
def test_memory_software_access_gates(tmp_path: Path, sw: str, readable: bool, writable: bool) -> None:
    root = compile_rdl(
        tmp_path, f"addrmap top {{ external mem {{memwidth=32;mementries=4;sw={sw};}} ram; }};"
    )
    master = RecordingMaster()
    soc = create(build_database(root), master=master)
    ram = soc.ram
    if readable:
        assert ram[0] == 0
        assert np.array_equal(ram[:], [0, 0, 0, 0])
    else:
        for operation in (
            lambda: ram[0],
            lambda: ram[:],
            lambda: ram.read(),
            lambda: soc.read_many([0], include_mem=True),
        ):
            with pytest.raises(AccessError):
                operation()
        assert master.reads == master.batches == []
    if writable:
        ram[0] = 7
        ram[1:] = [8, 9, 10]
        assert master.memory == {0: 7, 4: 8, 8: 9, 12: 10}
    else:
        for operation in (
            lambda: ram.write([1]),
            lambda: ram.__setitem__(0, 1),
            lambda: ram.__setitem__(slice(None), 1),
            lambda: soc.write_many([0], [1], include_mem=True),
        ):
            with pytest.raises(AccessError):
                operation()
        assert master.memory == {}
    assert len(soc.snapshot(include_mem=True)) == (4 if readable else 0)


def test_memory_arrays_dedup_paths_walk_and_find(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        mem m_t {memwidth=32;mementries=8;sw=rw;};
        addrmap top { external m_t banks[2][3] @ 0x100 += 0x80; external m_t other @ 0x500; };
    """,
    )
    master = RecordingMaster()
    db = build_database(root)
    soc = load(db.save(tmp_path / "db"), master=master)
    golden = {
        node.get_path(): node.absolute_address
        for node in root.top.descendants(unroll=True)
        if isinstance(node, MemNode)
    }
    assert {node.path: node.address for node in soc.walk()} == golden
    assert list(soc.walk(include_mem=False)) == []
    assert master.reads == master.batches == []
    assert not soc._child_cache
    assert soc.banks._cache == {}
    mem = soc.banks[1, 2]
    assert mem is soc.banks[1][2]
    assert mem._type is soc.other._type
    assert db.memory_count == 7
    mem[7] = 41
    assert master.memory[mem.address + 28] == 41
    mem[1:4] = [11, 12, 13]
    assert np.array_equal(mem[1:4], [11, 12, 13])
    assert soc.find(mem.address + 31) is mem
    assert soc.find(mem.address + 32) is None
    assert soc.find(0xFFFFFF) is None
    assert len(soc.banks._cache) == 1
    addresses = sorted(base + i * 4 for base in golden.values() for i in range(8))
    assert np.array_equal(soc.snapshot_addresses(include_mem=True), addresses)
    assert np.array_equal(soc.snapshot(include_mem=True), [master.memory.get(a, 0) for a in addresses])


def test_memory_snapshots_opt_in_and_register_overlap_policies(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        REG
        + """
        addrmap top {
            external mem {memwidth=32;mementries=8;sw=rw;r_t regs[2];} ram @ 0x100;
            r_t ordinary @ 0x200;
        };
    """,
    )
    master = RecordingMaster()
    soc = create(build_database(root), master=master)
    soc.ram.write(np.arange(8, dtype=np.uint32))
    soc.ordinary.write(19)
    assert np.array_equal(soc.snapshot_addresses(), [0x100, 0x104, 0x200])
    assert np.array_equal(soc.snapshot(), [0, 1, 19])
    assert soc.database._layout_with_mem is None
    assert soc.find(0x104) is soc.ram.regs[1]
    assert soc.find(0x108) is soc.ram
    assert np.array_equal(soc.snapshot_addresses(include_mem=True), [*range(0x100, 0x120, 4), 0x200])
    assert np.array_equal(soc.snapshot(include_mem=True), [*range(8), 19])
    assert np.array_equal(soc.ram.snapshot(include_mem=True), np.arange(8))
    soc.write_many([0x108, 0x10C], [30, 40], include_mem=True)
    assert np.array_equal(soc.read_many([0x10C, 0x108], include_mem=True), [40, 30])


def test_default_snapshot_never_expands_huge_memory(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        addrmap top { external mem {memwidth=64;mementries=1073741824;sw=r;} huge; };
    """,
    )
    master = RecordingMaster()
    db = build_database(root)
    soc = create(db, master=master)
    assert db.table_bytes < 1000
    assert soc.huge.size == 8 * 1073741824
    assert soc.snapshot().size == 0
    assert soc.snapshot_addresses().size == 0
    assert db._layout_with_mem is None
    assert [mem.path for mem in soc.walk()] == ["top.huge"]
    assert soc.find(soc.huge.size - 1) is soc.huge
    assert master.reads == master.batches == []


def test_legacy_memory_database_loads_without_inventing_geometry(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        REG
        + """
        addrmap top {r_t ctrl; external mem {memwidth=32;mementries=4;sw=rw;} ram @ 0x100;};
    """,
    )
    db = build_database(root)
    types = db.types.copy()
    memory_ids = np.flatnonzero(types["kind"] == 3)
    types["width"][memory_ids] = 0
    types["access"][memory_ids] = 0
    metadata = {
        **db.metadata,
        "types": [
            {k: v for k, v in meta.items() if k not in ("entries", "sw")} if i in memory_ids else meta
            for i, meta in enumerate(db.type_metadata)
        ],
    }
    old = RegisterDatabase(types, db.edges, db.dims, metadata)
    soc = load(old.save(tmp_path / "old"), master=MockMaster())
    soc.ctrl.write(17)
    assert soc.ctrl.read(raw=True) == 17
    assert soc.ram.address == 0x100 and soc.ram.size == 16
    assert soc.find(0x108) is soc.ram
    with pytest.raises(NotSupportedError, match="re-export"):
        soc.ram.read()
    assert np.array_equal(soc.snapshot(), [17])


def test_memrich_benchmark_contains_arrays_without_changing_register_count(tmp_path: Path) -> None:
    from benchmarks.scaling import make_rdl

    text, expression = make_rdl("memrich", 1024)
    db = build_database(compile_rdl(tmp_path, text))
    soc = create(db, master=MockMaster())
    assert db.register_count == 1024
    assert db.memory_count == 6
    assert len(soc.ram) == 4096
    assert len(soc.banks[1][1]) == 1024
    eval(expression, {"s": soc}).write(17)
    soc.banks[1][1][1000] = 31
    assert soc.banks[1][1][1000] == 31


def test_native_memrich_variant_preserves_memory_population_and_geometry(tmp_path: Path) -> None:
    from benchmarks.scaling import make_rdl

    data = create(build_database(compile_rdl(tmp_path, make_rdl("memrich", 1024)[0])))
    native = create(build_database(compile_rdl(tmp_path, make_rdl("memrich", 1024, backend="native")[0])))

    def geometry(soc: Node) -> list[tuple[int, int, int, int]]:
        return [
            (node.address, node.size, node.entries, node.width)
            for node in soc.walk()
            if isinstance(node, Memory)
        ]

    assert geometry(data) == geometry(native)
    assert data.database.register_count == native.database.register_count == 1024
    assert native.bank3.address == data.banks[1][1].address


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="Native array-of-mem: descriptors/memories.hpp.jinja:10 uses mem.address_offset with unknown index",
)
def test_native_memory_arrays_remain_an_explicit_export_gap(tmp_path: Path) -> None:
    from benchmarks.scaling import make_rdl
    from peakrdl_pybind11 import Pybind11Exporter

    root = compile_rdl(tmp_path, make_rdl("memrich", 1024, backend="data")[0])
    try:
        Pybind11Exporter().export(root.top, tmp_path / "native", soc_name="memrich")
    except ValueError as error:
        assert "Index of array element must be known to derive address" in str(error)
        raise


def test_memory_snapshot_retains_destructive_register_read_guard(tmp_path: Path) -> None:
    root = compile_rdl(
        tmp_path,
        """
        addrmap top {
            external mem {
                memwidth=32;mementries=8;sw=rw;
                reg {field {sw=r;hw=w;onread=rclr;} value[31:0];} status;
            } ram;
        };
    """,
    )
    master = RecordingMaster()
    soc = create(build_database(root), master=master)
    assert np.array_equal(soc.snapshot_addresses(include_mem=True), np.arange(0, 32, 4))
    with no_side_effects(), pytest.raises(SideEffectError):
        soc.snapshot(include_mem=True)
    assert master.reads == master.batches == []
