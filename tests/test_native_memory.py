"""Native memory windows: the MemView surface, entry-less memories and arrays of memories.

Every test builds a real generated module through ``tests/_generated_build.py``.
Where the build-free data backend defines the behaviour, the native module is
checked against it operation by operation, including the bus traffic.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.masters.base import AccessOp
from peakrdl_pybind11.runtime import MemView
from peakrdl_pybind11.runtime.errors import AccessError
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

MEMORY_RDL = """
addrmap memsoc {
    reg word_t { field { sw = rw; hw = r; } data[31:0] = 0; };
    word_t ctrl @ 0x3000;
    external mem {
        mementries = 16;
        memwidth = 32;
        sw = rw;
        word_t word;
    } ram @ 0x0;
    external mem { mementries = 8; memwidth = 32; sw = r; } rom @ 0x100;
    external mem { mementries = 8; memwidth = 32; sw = w; } wom @ 0x200;
    external mem { mementries = 4; memwidth = 16; sw = rw; } banks[2][3] @ 0x1000 += 0x10;
    external mem { mementries = 4; memwidth = 64; sw = r; } roms[2] @ 0x2000 += 0x20;
};
"""


class RecordingMaster(MockMaster):
    """Python master that logs every bus operation in issue order."""

    def __init__(self) -> None:
        super().__init__()
        self.log: list[tuple[Any, ...]] = []

    def read(self, address: int, width: int) -> int:
        self.log.append(("read", address, width))
        return super().read(address, width)

    def write(self, address: int, value: int, width: int) -> None:
        self.log.append(("write", address, value, width))
        super().write(address, value, width)

    def read_many(self, ops: Sequence[AccessOp]) -> list[int]:
        self.log.append(("read_many", tuple((op.address, op.width) for op in ops)))
        return super().read_many(ops)

    def write_many(self, ops: Sequence[AccessOp]) -> None:
        self.log.append(("write_many", tuple((op.address, op.value, op.width) for op in ops)))
        super().write_many(ops)


@pytest.fixture(scope="module")
def module(tmp_path_factory: pytest.TempPathFactory) -> Any:
    return build_generated_module(tmp_path_factory.mktemp("native_memory"), MEMORY_RDL, "memsoc")


def _native(module: Any) -> tuple[Any, RecordingMaster]:
    master = RecordingMaster()
    soc = module.create()
    soc.attach_master(master)
    return soc, master


def _data(tmp_path: Path) -> tuple[Any, RecordingMaster]:
    source = tmp_path / "memsoc.rdl"
    source.write_text(MEMORY_RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    master = RecordingMaster()
    return create(build_database(compiler.elaborate()), master=master), master


def test_memories_without_registers_build_with_their_geometry(module: Any) -> None:
    soc, _ = _native(module)
    geometry = [
        (len(mem), mem.depth, mem.word_width, mem.base_address, mem.size_bytes)
        for mem in (soc.rom, soc.wom, soc.ram, soc.banks[1][2], soc.roms[1])
    ]
    assert geometry == [
        (8, 8, 32, 0x100, 32),
        (8, 8, 32, 0x200, 32),
        (16, 16, 32, 0x0, 64),
        (4, 4, 16, 0x1050, 8),
        (4, 4, 64, 0x2020, 32),
    ]


def test_integer_index_transfers_one_word(module: Any) -> None:
    soc, master = _native(module)
    soc.ram[3] = 0x1234
    assert master.log == [("write", 0xC, 0x1234, 4)]
    assert soc.ram[3] == 0x1234
    assert soc.ram[-13] == 0x1234
    assert isinstance(soc.ram[3], int)
    soc.banks[1][2][3] = 0xBEEF
    assert master.memory[0x1056] == 0xBEEF
    with pytest.raises(IndexError):
        soc.ram[16]
    with pytest.raises(IndexError):
        soc.ram[-17] = 0
    with pytest.raises(ValueError, match="16-bit"):
        soc.banks[0][0][0] = 0x10000
    with pytest.raises(ValueError, match="32-bit"):
        soc.ram[0] = -1


def test_slices_are_live_views_with_burst_snapshots(module: Any) -> None:
    soc, master = _native(module)
    view = soc.ram[2:6]
    assert isinstance(view, MemView)
    assert len(view) == 4
    master.write(0x8, 7, 4)
    master.log.clear()
    snapshot = view.copy()
    assert snapshot.dtype == np.uint32
    assert snapshot.tolist() == [7, 0, 0, 0]
    assert master.log == [("read_many", ((0x8, 4), (0xC, 4), (0x10, 4), (0x14, 4)))]
    assert view.read().tolist() == [7, 0, 0, 0]
    assert view[0] == 7
    assert soc.roms[0][0:2].copy().dtype == np.uint64


def test_slice_assignment_is_one_burst(module: Any) -> None:
    soc, master = _native(module)
    soc.ram[0:4] = [1, 2, 3, 4]
    assert master.log == [("write_many", ((0x0, 1, 4), (0x4, 2, 4), (0x8, 3, 4), (0xC, 4, 4)))]
    soc.ram[:] = 9
    assert [master.memory[4 * i] for i in range(16)] == [9] * 16
    soc.banks[0][1][1:3] = np.array([5, 6], dtype=np.uint16)
    assert (master.memory[0x1012], master.memory[0x1014]) == (5, 6)


def test_numpy_interop_and_buffered_helpers(module: Any) -> None:
    soc, master = _native(module)
    soc.ram[:] = np.arange(16, dtype=np.uint32) * 3
    assert np.array_equal(np.asarray(soc.ram), np.arange(16, dtype=np.uint32) * 3)
    buf = np.zeros(4, dtype=np.uint32)
    soc.ram.read_into(buf, offset=4)
    assert buf.tolist() == [12, 15, 18, 21]
    soc.ram.write_from(np.array([100, 101], dtype=np.uint32), offset=14)
    assert soc.ram[14:16].copy().tolist() == [100, 101]
    with soc.ram.window(offset=0, length=4) as window:
        window[1] = 77
        assert soc.ram[1] == 3
    assert soc.ram[1] == 77
    assert [chunk.tolist() for chunk in soc.ram.iter_chunks(size=8)][1][:2] == [24, 27]
    assert list(soc.banks[1][1]) == [0, 0, 0, 0]


def test_access_policy_is_enforced_before_the_bus(module: Any) -> None:
    soc, master = _native(module)
    with pytest.raises(AccessError, match=r"memsoc\.rom is sw=r"):
        soc.rom[0] = 1
    with pytest.raises(AccessError):
        soc.rom[0:2] = [1, 2]
    with pytest.raises(AccessError):
        soc.roms[1][0] = 1
    with pytest.raises(AccessError, match=r"memsoc\.wom is sw=w"):
        soc.wom[0]
    with pytest.raises(AccessError):
        np.asarray(soc.wom)
    assert master.log == []
    soc.wom[2] = 5
    assert soc.rom[1] == 0
    assert master.log == [("write", 0x208, 5, 4), ("read", 0x104, 4)]


def test_memory_registers_are_attributes_at_their_rdl_offsets(module: Any) -> None:
    soc, master = _native(module)
    assert soc.ram.word.offset == soc.ram.base_address == 0
    soc.ram.word.write(0xAB)
    assert soc.ram[0] == 0xAB
    assert soc.ram.word.info.path == "memsoc.ram.word"


def test_arrays_of_memories_index_and_isolate_elements(module: Any) -> None:
    soc, master = _native(module)
    assert (len(soc.banks), len(soc.banks[0]), len(soc.roms)) == (2, 3, 2)
    assert soc.banks[1, 2] is soc.banks[1][2]
    addresses = [soc.banks[i][j].base_address for i in range(2) for j in range(3)]
    assert addresses == [0x1000 + 0x10 * k for k in range(6)]
    soc.banks[1][2][3] = 0xBEEF
    assert [soc.banks[i][j][3] for i in range(2) for j in range(3)] == [0, 0, 0, 0, 0, 0xBEEF]
    assert master.memory == {0x1056: 0xBEEF}


def test_memory_writes_join_an_open_transaction(module: Any) -> None:
    soc = module.create()
    master = module.MockMaster()
    soc.attach_master(master)
    with soc.transaction():
        soc.ram[1] = 5
        soc.ram[2:4] = [6, 7]
        assert master.read(0x4, 4) == 0
    assert [master.read(4 * i, 4) for i in range(1, 4)] == [5, 6, 7]


def _scenario(soc: Any) -> list[Any]:
    results: list[Any] = []
    soc.ram[3] = 0x55
    soc.ram[4:8] = [1, 2, 3, 4]
    results.append(soc.ram[3])
    results.append(np.asarray(soc.ram[2:9]).tolist())
    soc.banks[1][2][3] = 0xBEEF
    soc.banks[0][1][:] = 7
    results.append([np.asarray(soc.banks[i][j][:]).tolist() for i in range(2) for j in range(3)])
    results.append(int(soc.rom[5]))
    results.append(np.asarray(soc.roms[1][:]).tolist())
    soc.wom[7] = 0xFFFFFFFF
    results.append(list(soc.ram)[:5])
    for action in (lambda: soc.rom.__setitem__(0, 1), lambda: soc.wom[0]):
        with pytest.raises(AccessError) as error:
            action()
        results.append(str(error.value))
    return results


def test_native_memories_match_the_data_backend(module: Any, tmp_path: Path) -> None:
    native, native_master = _native(module)
    data, data_master = _data(tmp_path)
    assert _scenario(native) == _scenario(data)
    assert native_master.log == data_master.log
    assert native_master.memory == data_master.memory


def test_memrich_benchmark_shape_builds_natively(tmp_path: Path) -> None:
    from benchmarks.scaling import make_rdl

    text, expression = make_rdl("memrich", 1024)
    native = build_generated_module(tmp_path, text, "memrich").create()
    native.attach_master(MockMaster())
    source = tmp_path / "data.rdl"
    source.write_text(text)
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    data = create(build_database(compiler.elaborate()), master=MockMaster())

    def windows(soc: Any) -> list[tuple[int, int, int]]:
        mems = [soc.ram, soc.rom, *(soc.banks[i][j] for i in range(2) for j in range(2))]
        return [(mem.base_address, mem.depth, mem.word_width) for mem in mems]

    assert windows(native) == windows(data)
    eval(expression, {"s": native}).write(17)
    native.banks[1][1][1000] = 31
    assert native.banks[1][1][1000] == 31
    assert native.banks[1][0][1000] == 0


NARROW_RDL = """
addrmap narrow {
    external mem { mementries = 4; memwidth = 12; sw = rw; } ram @ 0x0;
};
"""


def test_reads_are_masked_to_the_word_width(tmp_path: Path) -> None:
    # A 12-bit memory is accessed with 2-byte bus words; bits the bus drives
    # above bit 11 are not part of the word, on either backend.
    native_dir = tmp_path / "native"
    native_dir.mkdir()
    native = build_generated_module(native_dir, NARROW_RDL, "narrow").create()
    source = tmp_path / "narrow.rdl"
    source.write_text(NARROW_RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    data = create(build_database(compiler.elaborate()))
    for soc in (native, data):
        master = RecordingMaster()
        soc.attach_master(master)
        master.memory[0x2] = 0xFFFF
        assert soc.ram[1] == 0xFFF
        assert [int(v) for v in soc.ram.read_block(0, 2)] == [0, 0xFFF]
