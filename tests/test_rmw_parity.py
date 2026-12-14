"""Read-modify-write puts the same value on the bus in both backends.

``field.write(v)`` and ``reg.modify(...)`` must change only the named fields:
untouched fields with an ``onwrite`` side effect get their no-op value, and
every other bit -- including bits no field describes -- goes back as read.
The data backend used to zero undescribed bits and read-only fields; the
native backend used to write pending write-1-to-clear flags back as 1.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from systemrdl import RDLCompiler
from systemrdl.node import RootNode

from peakrdl_pybind11 import Pybind11Exporter
from peakrdl_pybind11._rmw import rmw_payload, side_effect_masks
from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import CallbackMaster

SOC_NAME = "rmw_parity_soc"

RDL = """
addrmap rmw_parity_soc {
    // Two plain fields and a write-1-to-clear flag; bits 7:3 and 31:9 are
    // not described by any field.
    reg {
        field { sw = rw; hw = r; } en[0:0] = 0;
        field { sw = rw; hw = r; } mode[2:1] = 0;
        field { sw = rw; hw = w; woclr; } done[8:8] = 0;
    } ctrl @ 0x0;

    // Every onwrite policy that has a no-op value, next to a plain field, a
    // read-only field and undescribed bits (11 and 31:24).
    reg {
        field { sw = rw; hw = r; } plain[3:0] = 0;
        field { sw = r;  hw = w; } status[7:4];
        field { sw = rw; hw = w; onwrite = woclr; } w1c[8:8] = 0;
        field { sw = rw; hw = w; onwrite = woset; } w1s[9:9] = 0;
        field { sw = rw; hw = w; onwrite = wot; } w1t[10:10] = 0;
        field { sw = rw; hw = w; onwrite = wzc; } w0c[13:12] = 0;
        field { sw = rw; hw = w; onwrite = wzs; } w0s[14:14] = 0;
        field { sw = rw; hw = w; onwrite = wzt; } w0t[15:15] = 0;
        field { sw = rw; hw = r; } other[23:16] = 0;
    } mixed @ 0x4;

    // Plain fields only, with bits 31:16 undescribed.
    reg {
        field { sw = rw; hw = r; } lo[7:0] = 0;
        field { sw = rw; hw = r; } hi[15:8] = 0;
    } plain @ 0x8;
};
"""

# (id, register, value on the bus before, operation, value that must be written)
CASES: list[tuple[str, str, int, Callable[[Any], None], int]] = [
    # The bug report: bit 31 undescribed and set, done pending, en set.
    ("ctrl.mode.write", "ctrl", 0x8000_0101, lambda s: s.ctrl.mode.write(2), 0x8000_0005),
    ("ctrl.modify-kwargs", "ctrl", 0x8000_0101, lambda s: s.ctrl.modify(mode=2), 0x8000_0005),
    ("ctrl.modify-mask", "ctrl", 0x8000_0101, lambda s: s.ctrl.modify(0x4, 0x6), 0x8000_0005),
    ("ctrl.en.write", "ctrl", 0x8000_0101, lambda s: s.ctrl.en.write(0), 0x8000_0000),
    ("ctrl.all-plain-named", "ctrl", 0x8000_0101, lambda s: s.ctrl.modify(en=0, mode=3), 0x8000_0006),
    # Naming the flag writes its action bit and still leaves the rest alone.
    ("ctrl.done.write", "ctrl", 0x8000_0101, lambda s: s.ctrl.done.write(1), 0x8000_0101),
    # Every bit reads 1: untouched w1* fields are written 0, w0* fields 1.
    ("mixed.plain.write", "mixed", 0xFFFF_FFFF, lambda s: s.mixed.plain.write(5), 0xFFFF_F8F5),
    ("mixed.w1c.write", "mixed", 0xFFFF_FFFF, lambda s: s.mixed.w1c.write(1), 0xFFFF_F9FF),
    ("mixed.w0c.write", "mixed", 0xFFFF_FFFF, lambda s: s.mixed.w0c.write(0), 0xFFFF_C8FF),
    ("mixed.modify", "mixed", 0xFFFF_FFFF, lambda s: s.mixed.modify(other=0xAB, w1s=1), 0xFFAB_FAFF),
    # Every bit reads 0: the no-op value does not depend on what was read.
    ("mixed.zero", "mixed", 0x0000_0000, lambda s: s.mixed.plain.write(5), 0x0000_F005),
    ("plain.lo.write", "plain", 0xDEAD_BEEF, lambda s: s.plain.lo.write(0x12), 0xDEAD_BE12),
    ("plain.all-named", "plain", 0xDEAD_BEEF, lambda s: s.plain.modify(lo=1, hi=2), 0xDEAD_0201),
]
CASE_IDS = [case[0] for case in CASES]
OFFSETS = {"ctrl": 0x0, "mixed": 0x4, "plain": 0x8}


class Bus:
    """Plain storage that records every access; it models no side effects."""

    def __init__(self, memory: dict[int, int]) -> None:
        self.memory = dict(memory)
        self.log: list[tuple[str, int, int]] = []

    def read(self, address: int, width: int) -> int:
        value = self.memory.get(address, 0)
        self.log.append(("R", address, value))
        return value

    def write(self, address: int, value: int, width: int) -> None:
        self.log.append(("W", address, value))
        self.memory[address] = value


def _compile(tmp_path: Path) -> RootNode:
    source = tmp_path / f"{SOC_NAME}.rdl"
    source.write_text(RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    return compiler.elaborate()


def _data_soc(root: RootNode, bus: Bus) -> Any:
    return create(build_database(root), master=CallbackMaster(bus.read, bus.write))


def test_payload_rule() -> None:
    fields = [(0, 1, None), (1, 2, None), (8, 1, "woclr"), (12, 2, "wzc"), (16, 1, "wuser")]
    side_effect, neutral_ones = side_effect_masks(fields)
    assert (side_effect, neutral_ones) == (0x1_3100, 0x3000)
    # mode=2 from en=1, done=1, wzc=0, bit 31 set: only mode changes on the wire.
    assert rmw_payload(0x8000_0101, 0x4, 0x6, side_effect, neutral_ones) == 0x8000_3005
    # A named side-effect field carries the caller's bits, not its no-op value.
    assert rmw_payload(0x8000_0101, 0x1100, 0x3100, side_effect, neutral_ones) == 0x8000_1101


@pytest.mark.parametrize("name,register,before,operation,expected", CASES, ids=CASE_IDS)
def test_data_backend_bus_values(
    tmp_path: Path,
    name: str,
    register: str,
    before: int,
    operation: Callable[[Any], None],
    expected: int,
) -> None:
    address = OFFSETS[register]
    bus = Bus({address: before})
    operation(_data_soc(_compile(tmp_path), bus))
    assert bus.log == [("R", address, before), ("W", address, expected)]


def test_native_codegen_emits_masks_per_register_type(tmp_path: Path) -> None:
    output = tmp_path / "out"
    Pybind11Exporter().export(_compile(tmp_path).top, str(output), soc_name=SOC_NAME)
    header = (output / f"{SOC_NAME}_descriptors.hpp").read_text()

    def body(register: str) -> str:
        start = header.index(f"class {SOC_NAME}__{register}_t : public RegisterBase")
        return header[start : header.index("// Field:", start)]

    assert "rmw_side_effect_mask() const override { return 0x100ULL; }" in body("ctrl")
    assert "rmw_neutral_ones" not in body("ctrl")
    assert "rmw_side_effect_mask() const override { return 0xF700ULL; }" in body("mixed")
    assert "rmw_neutral_ones() const override { return 0xF000ULL; }" in body("mixed")
    # A register of plain fields keeps the base-class defaults.
    assert "rmw_side_effect_mask" not in body("plain")
    assert "rmw_neutral_ones" not in body("plain")


def test_fields_named_like_the_mask_hooks_do_not_collide(tmp_path: Path) -> None:
    source = tmp_path / "hooks.rdl"
    source.write_text(
        """
        addrmap hooks_soc {
            reg {
                field { sw = rw; hw = r; } rmw_side_effect_mask[0:0] = 0;
                field { sw = rw; hw = w; onwrite = wzc; } rmw_neutral_ones[1:1] = 0;
            } hooked @ 0x0;
        };
        """
    )
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    output = tmp_path / "out"
    Pybind11Exporter().export(compiler.elaborate().top, str(output), soc_name="hooks_soc")
    header = (output / "hooks_soc_descriptors.hpp").read_text()
    assert "rmw_side_effect_mask_kw_field rmw_side_effect_mask_kw{this};" in header
    assert "rmw_neutral_ones_kw_field rmw_neutral_ones_kw{this};" in header


def _build_native(workdir: Path) -> ModuleType:
    if shutil.which("cmake") is None:
        pytest.skip("cmake is unavailable")
    pybind11 = pytest.importorskip("pybind11")

    output = workdir / "out"
    Pybind11Exporter().export(_compile(workdir).top, str(output), soc_name=SOC_NAME)
    build = output / "build"
    env = os.environ.copy()
    prefix = str(pybind11.get_cmake_dir())
    if env.get("CMAKE_PREFIX_PATH"):
        prefix = os.pathsep.join((prefix, env["CMAKE_PREFIX_PATH"]))
    env["CMAKE_PREFIX_PATH"] = prefix
    for command in (
        ["cmake", "-S", str(output), "-B", str(build), f"-DPython_EXECUTABLE={sys.executable}"],
        ["cmake", "--build", str(build), "--config", "Release"],
    ):
        result = subprocess.run(command, cwd=output, env=env, capture_output=True, text=True, timeout=600)
        if result.returncode:
            pytest.fail(f"command failed ({' '.join(command)}):\n{result.stdout}\n{result.stderr}")

    extensions = [
        path
        for path in build.rglob(f"_{SOC_NAME}_native*")
        if path.is_file() and path.suffix in (".so", ".pyd")
    ]
    assert extensions, "native extension was not produced"
    shutil.copy2(extensions[0], output / SOC_NAME / extensions[0].name)

    sys.path.insert(0, str(output))
    try:
        return importlib.import_module(SOC_NAME)
    finally:
        sys.path.remove(str(output))


@pytest.fixture(scope="module")
def native_module(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    return _build_native(tmp_path_factory.mktemp("rmw_parity_native"))


def _native_soc(module: ModuleType, bus: Bus) -> Any:
    soc = module.create()
    soc.attach_master(module.CallbackMaster(bus.read, bus.write))
    return soc


@pytest.mark.integration
@pytest.mark.parametrize("name,register,before,operation,expected", CASES, ids=CASE_IDS)
def test_backends_write_the_same_value(
    tmp_path: Path,
    native_module: ModuleType,
    name: str,
    register: str,
    before: int,
    operation: Callable[[Any], None],
    expected: int,
) -> None:
    address = OFFSETS[register]
    data_bus, native_bus = Bus({address: before}), Bus({address: before})
    operation(_data_soc(_compile(tmp_path), data_bus))
    operation(_native_soc(native_module, native_bus))
    assert native_bus.log == [("R", address, before), ("W", address, expected)]
    assert data_bus.log == native_bus.log


@pytest.mark.integration
def test_native_context_keeps_staged_side_effect_bits(native_module: ModuleType) -> None:
    # Inside ``with reg:`` the cache is the value written on exit, so a staged
    # write-1-to-clear bit must survive a later staged field write.
    bus = Bus({0x0: 0x8000_0001})
    soc = _native_soc(native_module, bus)
    with soc.ctrl as ctrl:
        ctrl.done.write(1)
        ctrl.mode.write(2)
    assert bus.log == [("R", 0x0, 0x8000_0001), ("W", 0x0, 0x8000_0105)]


@pytest.mark.integration
def test_native_context_writes_back_a_pending_side_effect_bit(native_module: ModuleType) -> None:
    # Documented in docs/concepts/values_and_io.rst (rmw-context): the exit
    # write keeps every untouched bit as read, so an unrelated staged write
    # clears a write-1-to-clear flag that was pending on entry. modify() outside
    # the context neutralizes it instead (0x8000_0005, see CASES).
    bus = Bus({0x0: 0x8000_0101})
    soc = _native_soc(native_module, bus)
    with soc.ctrl as ctrl:
        ctrl.mode.write(2)
    assert bus.log == [("R", 0x0, 0x8000_0101), ("W", 0x0, 0x8000_0105)]
