"""Behavioral parity for the optional prebuilt middleware."""

import ctypes
import importlib.util
import random
import sys

import pytest

from peakrdl_pybind11.masters import (
    AccessOp,
    MockMaster,
    NativeMockMaster,
    NativeRecordingMaster,
    NativeReplayMaster,
    RecordingMaster,
    ReplayMaster,
    ReplayMismatchError,
    native_available,
)
from peakrdl_pybind11.masters import native


@pytest.fixture
def require_native():
    if not native_available():
        pytest.skip("optional middleware extension is absent")


def transactions(seed=136, count=160):
    rng = random.Random(seed)
    return [
        (rng.choice(("read", "write")), rng.randrange(8) * 8, rng.getrandbits(64), rng.choice((1, 2, 4, 8)))
        for _ in range(count)
    ]


def without_time(events):
    return [{k: v for k, v in e.items() if k != "timestamp"} for e in events]


def test_recording_and_batches_match_python(require_native, tmp_path):
    python = RecordingMaster(MockMaster())
    compiled = NativeRecordingMaster(NativeMockMaster())
    for op, address, value, width in transactions():
        if op == "write":
            python.write(address, value, width)
            compiled.write(address, value, width)
        else:
            assert compiled.read(address, width) == python.read(address, width)
    ops = [AccessOp(i * 8, i * 123, 8) for i in range(16)]
    python.write_many(ops)
    compiled.write_many(ops)
    assert python.read_many(ops) == compiled.read_many(ops)
    assert without_time(python.events) == without_time(compiled.events)
    times = [event["timestamp"] for event in compiled.events]
    assert times == sorted(times) and times[0] >= 0
    snapshot = compiled.events
    snapshot.clear()
    assert compiled.events
    for suffix in (".json", ".ndjson"):
        path = tmp_path / ("trace" + suffix)
        compiled.save(path)
        loaded = NativeReplayMaster.from_file(path)
        assert loaded.events == compiled.events
    replay = NativeReplayMaster(compiled)
    for event in compiled.events:
        if event["op"] == "read":
            assert replay.read(event["address"], event["width"]) == event["value"]
        else:
            replay.write(event["address"], event["value"], event["width"])


@pytest.mark.parametrize("strict", [False, True])
def test_replay_random_consumption_matches_python(require_native, strict):
    recorder = RecordingMaster(MockMaster())
    ops = transactions()
    for op, address, value, width in ops:
        getattr(recorder, op)(address, value, width) if op == "write" else recorder.read(address, width)
    python = ReplayMaster(recorder.events, strict=strict)
    compiled = NativeReplayMaster(recorder.events, strict=strict)
    for op, address, value, width in transactions(seed=137, count=80) + ops:
        args = (address, value, width) if op == "write" else (address, width)
        try:
            expected = getattr(python, op)(*args)
        except ReplayMismatchError as error:
            with pytest.raises(ReplayMismatchError) as actual:
                getattr(compiled, op)(*args)
            assert actual.value.expected == error.expected
            assert actual.value.actual == error.actual
            assert str(actual.value) == str(error)
        else:
            assert getattr(compiled, op)(*args) == expected


def test_replay_legacy_width_and_exhaustion(require_native):
    events = [{"op": "read", "address": 0, "value": 23}]
    for cls in (ReplayMaster, NativeReplayMaster):
        replay = cls(events)
        with pytest.raises(ReplayMismatchError):
            replay.read(1, 4)
        assert replay.read(0, 8) == 23
        with pytest.raises(ReplayMismatchError) as error:
            replay.read(0, 8)
        assert error.value.expected is None


def test_native_optional_import_uses_original_masters(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "peakrdl_pybind11._native", None)
    spec = importlib.util.spec_from_file_location(
        "peakrdl_pybind11.masters._fallback_native", native.__file__
    )
    fallback = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fallback)
    assert not fallback.native_available()
    recorder = fallback.NativeRecordingMaster(fallback.NativeMockMaster())
    recorder.write(4, 0x123456, 2)
    assert recorder.read(4, 2) == 0x3456
    assert fallback.NativeReplayMaster(recorder.events).events == recorder.events
    assert isinstance(recorder, RecordingMaster)
    from peakrdl_pybind11.datadriven import build_database, create
    from tests.test_native_simulation import compile_soc

    sim = fallback.NativeSimMaster()
    cache = fallback.NativeCachingLayer(sim)
    chain = fallback.NativeObserverChain(cache)
    record = fallback.NativeRecordingMaster(chain)
    soc = create(build_database(compile_soc(tmp_path)), master=record)
    with chain.observe() as scope:
        soc.clear.write(3)
        assert int(soc.clear.read(raw=True)) == 3
        assert int(soc.clear.read(raw=True)) == 0
    assert [event.value for event in scope.events] == [3, 3, 0]
    assert [event.path for event in scope.events] == ["middleware_soc.clear"] * 3
    replay = fallback.NativeReplayMaster(record)
    replay.write(0, 3, 4)
    assert replay.read(0, 4) == 3
    assert replay.read(0, 4) == 0
    record.clear()
    assert record.events == []


def bad_abi_owner():
    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("size", ctypes.c_uint32)]

    header = Header(999, ctypes.sizeof(Header))
    make_capsule = ctypes.pythonapi.PyCapsule_New
    make_capsule.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
    make_capsule.restype = ctypes.py_object
    capsule = make_capsule(ctypes.addressof(header), b"peakrdl_pybind11.master.v1", None)

    class Owner:
        def __peakrdl_master_capsule__(self):
            return capsule

    owner = Owner()
    owner.header = header
    return owner


def test_version_mismatch_is_rejected(require_native):
    from peakrdl_pybind11 import _native

    with pytest.raises(ValueError, match="unsupported PeakRDL master ABI version: 999"):
        _native.MiddlewareMaster(bad_abi_owner())


def test_python_transport_errors_survive_capsule(require_native):
    class Failing:
        def read(self, address, width):
            raise PermissionError("transport denied")

        def write(self, address, value, width):
            raise TimeoutError("transport timeout")

    recorder = NativeRecordingMaster(Failing())
    with pytest.raises(PermissionError, match="transport denied"):
        recorder.read(0, 4)
    with pytest.raises(TimeoutError, match="transport timeout"):
        recorder.write(0, 1, 4)
    assert recorder.events == []


def test_native_replay_accepts_a_python_recorder():
    # NativeReplayMaster(RecordingMaster(...)) must work with or without the
    # extension, like the Python fallback (PR #144 review).
    recorder = RecordingMaster(MockMaster())
    recorder.write(0, 0x5A, 4)
    assert recorder.read(0, 4) == 0x5A
    replay = NativeReplayMaster(recorder)
    replay.write(0, 0x5A, 4)
    assert replay.read(0, 4) == 0x5A
    with pytest.raises(ReplayMismatchError):
        replay.read(0, 4)
