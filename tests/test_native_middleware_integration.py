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
    NativeCachingLayer,
    NativeMockMaster,
    NativeObserverChain,
    NativeRecordingMaster,
    NativeSimMaster,
    native_available,
)
from tests.test_native_middleware import bad_abi_owner
from tests.test_native_simulation import compile_soc

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module", params=[0, 1], ids=["single", "split-independent-internals"])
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
    # Give the split module a distinct pybind11 internals registry. Interop must
    # still work in both directions: no pybind11/C++ types cross the capsule.
    abi_flags = ["-DCMAKE_CXX_FLAGS=-DPYBIND11_INTERNALS_VERSION=136"] if request.param else []
    for command in (
        [
            "cmake",
            "-S",
            str(out),
            "-B",
            str(build),
            f"-DPython_EXECUTABLE={sys.executable}",
            "-DCMAKE_BUILD_TYPE=Release",
            *abi_flags,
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


def test_all_layers_stack_inside_generated_module(chip):
    from peakrdl_pybind11.runtime.errors import NotSupportedError

    sim = NativeSimMaster()
    cache = NativeCachingLayer(sim)
    chain = NativeObserverChain(cache)
    record = NativeRecordingMaster(chain)
    soc = chip.create()
    soc.attach_master(record)
    with pytest.raises(NotSupportedError):
        cache.cache_for(soc.clear, 10)
    events = []
    chain.add_read(events.append, where="*.w1s")
    soc.w1s.write(3)
    cache.cache_for(soc.w1s, 10)
    assert int(soc.w1s.read(raw=True)) == 3
    sim.write(8, 4, 4)
    assert int(soc.w1s.read(raw=True)) == 3
    cache.invalidate_cache(soc.w1s)
    assert int(soc.w1s.read(raw=True)) == 7
    assert [event.value for event in events] == [3, 3, 7]
    assert [event.path for event in events] == ["middleware_soc.w1s"] * 3
    assert [(event["op"], event["value"]) for event in record.events] == [
        ("write", 3),
        ("read", 3),
        ("read", 3),
        ("read", 7),
    ]


def test_transport_exception_crosses_generated_capsule(chip):
    class Denied:
        def read(self, address, width):
            raise PermissionError("read denied")

        def write(self, address, value, width):
            raise TimeoutError("write timed out")

    soc = chip.create()
    soc.attach_master(NativeRecordingMaster(Denied()))
    with pytest.raises(PermissionError, match="read denied"):
        soc.w1s.read(raw=True)
    with pytest.raises(TimeoutError, match="write timed out"):
        soc.w1s.write(1)


def test_generated_native_inner_transport_stays_native(chip):
    class GeneratedNative(chip.MockMaster):
        def read(self, address, width):
            raise AssertionError("generated native inner must use its C ABI")

        def write(self, address, value, width):
            raise AssertionError("generated native inner must use its C ABI")

    record = NativeRecordingMaster(NativeSimMaster(GeneratedNative()))
    soc = chip.create()
    soc.attach_master(record)
    soc.w1s.write(3)
    soc.w1s.write(4)
    assert int(soc.w1s.read(raw=True)) == 7
    ops = [AccessOp(8, 8, 4)]
    record.write_many(ops)
    assert record.read_many(ops) == [15]


def test_generated_python_inner_preserves_trampoline(chip):
    class PythonTransport(chip.Master):
        def __init__(self):
            super().__init__()
            self.values = {}

        def read(self, address, width):
            return self.values.get(address, 0)

        def write(self, address, value, width):
            self.values[address] = value

    transport = PythonTransport()
    soc = chip.create()
    soc.attach_master(transport)
    soc.w1s.write(11)
    assert int(soc.w1s.read(raw=True)) == 11
    recording = NativeRecordingMaster(transport)
    soc.attach_master(recording)
    soc.w1s.write(23)
    assert int(soc.w1s.read(raw=True)) == 23
    assert transport.values == {8: 23}


def test_observer_can_replace_attached_master_during_read(chip):
    soc = chip.create()
    observers = NativeObserverChain(NativeMockMaster())

    def replace(event):
        soc.attach_master(NativeSimMaster())

    observers.add_read(replace)
    soc.attach_master(NativeRecordingMaster(observers))
    soc.w1s.write(17)
    assert int(soc.w1s.read(raw=True)) == 17
    assert int(soc.w1s.read(raw=True)) == 0
    observers.clear()


def test_plain_python_transport_attaches_without_explicit_wrapping(chip):
    from peakrdl_pybind11.masters import MockMaster

    transport = MockMaster()
    soc = chip.create()
    soc.attach_master(transport)
    soc.w1c.write(0x12)
    soc.w1s.write(0x34)
    assert int(soc.w1c.read(raw=True)) == 0x12
    assert int(soc.w1s.read(raw=True)) == 0x34
    assert transport.memory == {4: 0x12, 8: 0x34}


def test_python_router_attachment_preserves_region_dispatch(chip):
    from peakrdl_pybind11.masters import MockMaster
    from peakrdl_pybind11.runtime.routing import Router

    first, second = MockMaster(), MockMaster()
    soc = chip.create()
    router = Router()
    router.attach_master(first, where=(0, 8))
    router.attach_master(second, where=(8, 16))
    soc.attach_master(router)
    soc.w1c.write(0x12)
    soc.w1s.write(0x34)
    assert int(soc.w1c.read(raw=True)) == 0x12
    assert int(soc.w1s.read(raw=True)) == 0x34
    assert first.memory == {4: 0x12}
    assert second.memory == {8: 0x34}


def test_routed_attachment_wraps_python_router_with_native_extension_present(chip):
    from peakrdl_pybind11.masters import MockMaster

    first, second = MockMaster(), MockMaster()
    soc = chip.create()
    soc.attach_master(first, where=(0, 8))
    soc.attach_master(second, where=(8, 16))
    soc.w1c.write(0x12)
    soc.w1s.write(0x34)
    assert int(soc.w1c.read(raw=True)) == 0x12
    assert int(soc.w1s.read(raw=True)) == 0x34
    assert first.memory == {4: 0x12}
    assert second.memory == {8: 0x34}


def test_routed_native_sim_gets_generated_soc_metadata(chip):
    # soc.attach_master(sim, where=...) installs a Router; the sim behind it
    # must still learn the SoC's side effects (PR #144 review).
    soc = chip.create()
    soc.attach_master(NativeSimMaster(), where=(0, 16))
    soc.clear.write(0xA5)
    assert int(soc.clear.read(raw=True)) == 0xA5
    assert int(soc.clear.read(raw=True)) == 0
    soc.w1s.write(0x13)
    soc.w1s.write(0x20)
    assert int(soc.w1s.read(raw=True)) == 0x33
