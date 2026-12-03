"""Interval routing, translated dies, batching, and automatic backend selection."""

from __future__ import annotations

import argparse
import random
from collections.abc import Sequence
from pathlib import Path

import pytest
from systemrdl import RDLCompiler
from systemrdl.node import RootNode

from peakrdl_pybind11.__peakrdl__ import Exporter
from peakrdl_pybind11.cli import _backend
from peakrdl_pybind11.datadriven import build_database, create, load
from peakrdl_pybind11.masters import AccessOp, MockMaster
from peakrdl_pybind11.runtime.routing import AddressWindow, Router, RoutingError

REG = "reg r_t { field { sw=rw; hw=r; } data[31:0]; };"


def compile_rdl(tmp_path: Path, body: str) -> RootNode:
    path = tmp_path / "routing.rdl"
    path.write_text(REG + body, encoding="utf-8")
    compiler = RDLCompiler()
    compiler.compile_file(str(path))
    return compiler.elaborate()


class BatchMaster:
    """Unhashable, equal-comparing masters must still be grouped by identity."""

    __hash__ = None

    def __init__(self) -> None:
        self.memory: dict[int, int] = {}
        self.read_batches: list[list[AccessOp]] = []
        self.write_batches: list[list[AccessOp]] = []
        self.single_reads = self.single_writes = 0

    def __eq__(self, other: object) -> bool:
        return isinstance(other, BatchMaster)

    def read(self, address: int, width: int = 4) -> int:
        self.single_reads += 1
        return self.memory.get(address, 0)

    def write(self, address: int, value: int, width: int = 4) -> None:
        self.single_writes += 1
        self.memory[address] = value

    def read_many(self, ops: Sequence[AccessOp]) -> list[int]:
        self.read_batches.append(list(ops))
        return [self.memory.get(op.address, 0) for op in ops]

    def write_many(self, ops: Sequence[AccessOp]) -> None:
        self.write_batches.append(list(ops))
        for op in ops:
            self.memory[op.address] = op.value


def test_ten_thousand_regions_boundaries_gaps_and_invalidation() -> None:
    router = Router()
    even, odd = BatchMaster(), BatchMaster()
    for i in range(10_000):
        router.attach_master(odd if i % 2 else even, where=(i * 16, i * 16 + 8))
    for i in range(10_000):
        expected = odd if i % 2 else even
        assert router.master_for(i * 16) is expected
        assert router.master_for(i * 16 + 7) is expected
    for address in (-1, 8, 159_992, 160_000):
        with pytest.raises(RoutingError):
            router.master_for(address)
    special = BatchMaster()
    router.attach_master(special, where=(16, 20))
    assert router.master_for(16) is special
    assert router.master_for(20) is odd
    fallback = BatchMaster()
    router.attach_master(fallback)
    assert router.master_for(8) is fallback
    assert router.master_for(0) is even


def test_overlapping_interval_index_matches_stable_specificity() -> None:
    rng = random.Random(912)
    fallback = BatchMaster()
    router = Router(fallback)
    regions = []
    for _ in range(300):
        start = rng.randrange(-100, 900)
        end = start + rng.randrange(1, 200)
        master = BatchMaster()
        router.attach_master(master, where=(start, end))
        regions.append((start, end, master))
    router.attach_master(BatchMaster(), where=(regions[0][0], regions[0][1]))
    for address in range(-101, 1100):
        matches = [
            (end - start, order, master)
            for order, (start, end, master) in enumerate(regions)
            if start <= address < end
        ]
        expected = min(matches, key=lambda item: item[:2])[2] if matches else fallback
        assert router.master_for(address) is expected


def test_router_batches_per_identity_and_restores_input_order() -> None:
    left, right = BatchMaster(), BatchMaster()
    router = Router()
    router.attach_master(left, where=(0, 8))
    router.attach_master(right, where=(8, 16))
    router.attach_master(left, where=(16, 24))
    ops = [AccessOp(0, 3), AccessOp(8, 5), AccessOp(16, 7), AccessOp(12, 9), AccessOp(0, 11)]
    router.write_many(ops)
    assert router.read_many(ops) == [11, 5, 7, 9, 11]
    assert [[op.address for op in batch] for batch in left.write_batches] == [[0, 16, 0]]
    assert [[op.address for op in batch] for batch in right.write_batches] == [[8, 12]]
    assert len(left.read_batches) == len(right.read_batches) == 1
    assert (left.single_reads, left.single_writes, right.single_reads, right.single_writes) == (0, 0, 0, 0)
    assert router.read_many([]) == []
    router.write_many([])
    assert len(left.read_batches) == len(right.read_batches) == 1
    with pytest.raises(RoutingError):
        router.write_many([AccessOp(0, 99), AccessOp(24, 1)])
    assert left.memory[0] == 11


def test_multi_die_windows_compose_local_routers_and_keep_batching() -> None:
    left, right = BatchMaster(), BatchMaster()
    die0, die1 = Router(), Router()
    die0.attach_master(left, where=(0x1000, 0x1100))
    die1.attach_master(right, where=(0x1000, 0x1100))
    system = Router()
    system.attach_window(die0, base=0x1_0000_0000, size=0x100, target_base=0x1000)
    system.attach_window(die1, base=0x2_0000_0000, size=0x100, target_base=0x1000)
    ops = [AccessOp(0x2_0000_0004, 17), AccessOp(0x1_0000_0008, 19), AccessOp(0x2_0000_0000, 23)]
    system.write_many(ops)
    assert system.read_many(ops) == [17, 19, 23]
    assert left.memory == {0x1008: 19}
    assert right.memory == {0x1004: 17, 0x1000: 23}
    assert len(left.read_batches) == len(right.read_batches) == 1
    assert [op.address for op in right.read_batches[0]] == [0x1004, 0x1000]
    system.write(0x1_0000_0000, 31)
    assert system.read(0x1_0000_0000) == 31
    assert left.single_reads == left.single_writes == 1
    with pytest.raises(RoutingError, match="outside address window"):
        system.write(0x1_0000_00FE, 37, 4)
    with pytest.raises(RoutingError):
        system.read(0x1_0000_0100)
    assert 0x10FE not in left.memory


def test_window_validates_entire_batch_before_io() -> None:
    master = BatchMaster()
    window = AddressWindow(master, base=0x1000, size=8)
    with pytest.raises(RoutingError):
        window.write_many([AccessOp(0x1000, 7), AccessOp(0x1006, 9)])
    assert master.memory == {}
    assert window.read_many([]) == []
    window.write_many([])
    assert master.read_batches == master.write_batches == []


def test_data_backend_create_with_router_and_translated_die(tmp_path: Path) -> None:
    root = compile_rdl(tmp_path, "addrmap top { r_t die0[2] @ 0x1000; r_t die1[2] @ 0x100000000; };")
    left, right = BatchMaster(), BatchMaster()
    router = Router()
    router.attach_window(left, base=0x1000, size=8)
    router.attach_window(right, base=0x100000000, size=8)
    soc = create(build_database(root), master=router)
    addresses = [0x100000004, 0x1000, 0x100000000, 0x1004]
    soc.write_many(addresses, [3, 5, 7, 9])
    assert soc.read_many(addresses).tolist() == [3, 5, 7, 9]
    assert left.memory == {0: 5, 4: 9}
    assert right.memory == {4: 3, 0: 7}
    assert len(left.read_batches) == len(right.read_batches) == 1
    soc.die1[1].write(11)
    assert soc.die1[1].read(raw=True) == 11
    assert right.memory[4] == 11


@pytest.mark.parametrize(
    "body",
    [
        "addrmap top { r_t one; r_t two; r_t three; };",
        "addrmap top { r_t regs[3]; };",
        "regfile block_t { r_t regs[3][2]; }; addrmap top { block_t a[2]; block_t b[3]; };",
        "regfile block_t #(longint N=2) { r_t regs[N]; }; addrmap top { block_t #(.N(3)) a; block_t #(.N(5)) b; };",
    ],
)
def test_auto_counts_instance_paths_not_types(
    tmp_path: Path, body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = compile_rdl(tmp_path, body)
    count = build_database(root).register_count
    monkeypatch.setattr(_backend, "_native_toolchain_available", lambda: True)
    assert _backend._register_count(root.top, count) == count
    assert _backend.select_backend(root.top, count) == "native"
    assert _backend.select_backend(root.top, count - 1) == "data"


def test_auto_counts_million_array_without_unrolling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = compile_rdl(tmp_path, "addrmap top { r_t regs[1000][1000]; };")
    monkeypatch.setattr(_backend, "_native_toolchain_available", lambda: True)
    assert _backend._register_count(root.top, 5000) == 5001
    assert _backend.select_backend(root.top) == "data"


@pytest.mark.parametrize(
    "cmake,compiler,cxx,expected",
    [
        (False, True, None, False),
        (True, False, None, False),
        (True, True, None, True),
        (True, True, "missing-compiler", False),
        (True, False, "'/custom path/cxx' --flag", True),
    ],
)
def test_auto_toolchain_detection(
    monkeypatch: pytest.MonkeyPatch, cmake: bool, compiler: bool, cxx: str | None, expected: bool
) -> None:
    executables = set()
    if cmake:
        executables.add("cmake")
    if compiler:
        executables.add("c++")
    executables.add("/custom path/cxx")
    monkeypatch.setattr(_backend.shutil, "which", lambda name: name if name in executables else None)
    if cxx is None:
        monkeypatch.delenv("CXX", raising=False)
    else:
        monkeypatch.setenv("CXX", cxx)
    assert _backend._native_toolchain_available() is expected


@pytest.mark.parametrize(
    "args,tools,expected",
    [
        ([], True, "native"),
        (["--auto-threshold", "1"], True, "data"),
        ([], False, "data"),
        (["--backend", "native", "--auto-threshold", "0"], False, "native"),
        (["--backend", "data"], True, "data"),
    ],
)
def test_cli_auto_and_explicit_backends_export_loadable_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], tools: bool, expected: str
) -> None:
    root = compile_rdl(tmp_path, "addrmap top { r_t regs[2]; };")
    monkeypatch.setattr(_backend, "_native_toolchain_available", lambda: tools)
    plugin = Exporter.__new__(Exporter)
    parser = argparse.ArgumentParser()
    parser.add_argument("-o", "--output")
    plugin.add_exporter_arguments(parser)
    out = tmp_path / "output"
    options = parser.parse_args(["-o", str(out), *args])
    plugin.do_export(root.top, options)
    if expected == "data":
        soc = load(out, master=MockMaster())
        soc.regs[1].write(19)
        assert soc.regs[1].read(raw=True) == 19
        assert not (out / "CMakeLists.txt").exists()
    else:
        assert (out / "CMakeLists.txt").is_file()
        assert not (out / "registers.npz").exists()


def test_cli_rejects_negative_auto_threshold() -> None:
    parser = argparse.ArgumentParser()
    Exporter.__new__(Exporter).add_exporter_arguments(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["--auto-threshold", "-1"])
