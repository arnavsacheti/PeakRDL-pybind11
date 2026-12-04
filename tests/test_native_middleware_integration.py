"""The package wheel and generated modules communicate only through C ABI v1."""

import importlib
import os
import shutil
import subprocess
import sys

import pytest

from peakrdl_pybind11 import Pybind11Exporter
from peakrdl_pybind11.masters import (
    AccessOp,
    NativeMockMaster,
    NativeRecordingMaster,
    NativeSimMaster,
    native_available,
)
from tests.test_native_middleware import bad_abi_owner
from tests.test_native_simulation import compile_soc

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module", params=[0, 1], ids=["single", "split"])
def chip(request, tmp_path_factory):
    if not native_available():
        pytest.skip("optional middleware extension is absent")
    pybind11 = pytest.importorskip("pybind11")
    if shutil.which("cmake") is None:
        pytest.skip("cmake unavailable")
    work = tmp_path_factory.mktemp("middleware_chip")
    name = f"middleware_chip_{request.param}"
    out = work / "out"
    Pybind11Exporter().export(compile_soc(work).top, str(out), soc_name=name, split_bindings=request.param)
    build = work / "build"
    env = {**os.environ, "pybind11_DIR": pybind11.get_cmake_dir()}
    for command in (
        [
            "cmake",
            "-S",
            str(out),
            "-B",
            str(build),
            f"-DPython_EXECUTABLE={sys.executable}",
            "-DCMAKE_BUILD_TYPE=Release",
        ],
        ["cmake", "--build", str(build), "--config", "Release", "-j", "2"],
    ):
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    extension = next(iter(list(build.rglob("*.so")) + list(build.rglob("*.pyd"))))
    shutil.copy(extension, out / name)
    sys.path.insert(0, str(out))
    try:
        yield importlib.import_module(name)
    finally:
        sys.path.remove(str(out))


def test_native_recording_sim_stack_and_lifetime(chip):
    soc = chip.create()
    record = NativeRecordingMaster(NativeSimMaster(NativeMockMaster()))
    soc.attach_master(record)
    soc.clear.write(0xA5)
    assert int(soc.clear.read(raw=True)) == 0xA5
    assert int(soc.clear.read(raw=True)) == 0
    soc.w1s.write(0x13)
    soc.w1s.write(0x20)
    assert int(soc.w1s.read(raw=True)) == 0x33
    soc.mixed.write(0x1201)
    assert int(soc.mixed.read(raw=True)) == 0x1200
    assert int(soc.mixed.read(raw=True)) == 0x12F0
    assert len(record.events) == 9
    # The SoC retains both the capsule and the owning stack after temporaries die.
    soc.attach_master(NativeRecordingMaster(NativeSimMaster()))
    soc.w1s.write(9)
    assert int(soc.w1s.read(raw=True)) == 9


def test_capsule_batches_and_wrapped_attachment(chip):
    recorder = NativeRecordingMaster(NativeSimMaster())
    wrapped = chip.wrap_master(recorder)
    soc = chip.create()
    soc.attach_master(wrapped)
    ops = [chip.AccessOp(8, 3, 4), chip.AccessOp(8, 4, 4)]
    wrapped.write_many(ops)
    assert wrapped.read_many(ops) == [7, 7]
    assert len(recorder.events) == 4
    # Inputs from the package's AccessOp class also work on the native object.
    assert recorder.read_many([AccessOp(8, 0, 4)]) == [7]


def test_generated_module_rejects_abi_version(chip):
    with pytest.raises(ValueError, match="unsupported PeakRDL master ABI version: 999"):
        chip.create().attach_master(bad_abi_owner())


def test_native_overrides_are_not_python_trampolines(chip):
    class NoPython(NativeSimMaster):
        def read(self, address, width):
            raise AssertionError("native access must not call Python overrides")

        def write(self, address, value, width):
            raise AssertionError("native access must not call Python overrides")

    soc = chip.create()
    soc.attach_master(NoPython())
    soc.w1s.write(7)
    assert int(soc.w1s.read(raw=True)) == 7
