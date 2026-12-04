"""Deterministic cache windows and observer parity with the Python runtime."""

import random
from types import SimpleNamespace

import pytest

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import (
    AccessOp,
    MockMaster,
    NativeCachingLayer,
    NativeMockMaster,
    NativeObserverChain,
    NativeRecordingMaster,
    NativeSimMaster,
)
from peakrdl_pybind11.masters._middleware import PythonCachingLayer, PythonObserverChain
from peakrdl_pybind11.runtime import caching, observers
from peakrdl_pybind11.runtime.errors import NotSupportedError
from tests.test_native_simulation import compile_soc


class CountingMaster(MockMaster):
    def __init__(self):
        super().__init__()
        self.calls = []

    def read(self, address, width):
        self.calls.append(("read", address, width))
        return super().read(address, width)

    def write(self, address, value, width):
        self.calls.append(("write", address, value, width))
        if value == 0xBAD:
            raise TimeoutError("write did not complete")
        super().write(address, value, width)


@pytest.mark.parametrize("layer_cls", [NativeCachingLayer, PythonCachingLayer])
def test_random_cache_windows_match_existing_register_cache(monkeypatch, layer_cls):
    now = [0.0]
    monkeypatch.setattr(caching.time, "monotonic", lambda: now[0])
    golden_bus, bus = CountingMaster(), CountingMaster()
    layer = layer_cls(bus, clock=lambda: now[0])

    class Register:
        info = SimpleNamespace(is_volatile=False, on_read=None)

        def __init__(self, address):
            self.address = address

        def read(self, *, raw=False):
            return golden_bus.read(self.address, 4)

        def write(self, value):
            golden_bus.write(self.address, value, 4)

    caching.register_cache_enhancement(Register, {})
    regs = {a: Register(a) for a in (0, 4, 8)}
    rng = random.Random(136)
    for _ in range(400):
        address = rng.choice(list(regs))
        reg = regs[address]
        op = rng.randrange(7)
        if op == 0:
            duration = rng.choice((-1, 0, 0.1, 3))
            reg.cache_for(duration)
            layer.cache_for(address, duration)
        elif op == 1:
            value = rng.randrange(256)
            reg.write(value)
            layer.write(address, value, 4)
        elif op == 2:
            assert reg.read(raw=True) == layer.read(address, 4, raw=True)
        elif op == 3:
            reg.invalidate_cache()
            layer.invalidate_cache(address)
        elif op == 4:
            now[0] += rng.choice((0.01, 0.1, 1))
        elif op == 5:
            # A hardware-side change must remain hidden during a cache window.
            value = rng.randrange(256)
            golden_bus.memory[address] = bus.memory[address] = value
        else:
            assert reg.read() == layer.read(address, 4)
        assert golden_bus.calls == bus.calls
    reg = regs[0]
    reg.cache_for(10)
    layer.cache_for(0, 10)
    assert reg.read() == layer.read(0, 4)
    for write in (lambda: reg.write(0xBAD), lambda: layer.write(0, 0xBAD, 4)):
        with pytest.raises(TimeoutError):
            write()
    assert reg.read() == layer.read(0, 4)
    assert golden_bus.calls == bus.calls


@pytest.mark.parametrize("layer_cls", [NativeCachingLayer, PythonCachingLayer])
def test_cache_widths_expiry_and_no_renewal(layer_cls):
    now = [0.0]
    bus = CountingMaster()
    bus.memory[0] = 0x12345678
    cache = layer_cls(bus, clock=lambda: now[0])
    cache.cache_for(0, 1)
    assert cache.read(0, 1) == 0x78
    assert cache.read(0, 4) == 0x12345678
    bus.memory[0] = 9
    assert cache.read(0, 4) == 0x12345678
    now[0] = 1  # Equality expires, and an expired window never renews itself.
    assert cache.read(0, 4) == 9
    bus.memory[0] = 10
    assert cache.read(0, 4) == 10
    cache.cache_for(0, 10)
    assert cache.read(0, 4) == 10
    cache.invalidate_cache()
    bus.memory[0] = 11
    assert cache.read(0, 4) == 11


@pytest.mark.parametrize("layer_cls", [NativeObserverChain, PythonObserverChain])
def test_observer_registration_and_filters_match_python(monkeypatch, layer_cls):
    now = [3.0]
    monkeypatch.setattr(observers.time, "monotonic", lambda: now[0])
    resolve = lambda address, op: f"top.r{address // 4}"
    golden_chain = observers.ObserverChain()
    golden = observers.register_master_extension(MockMaster(), golden_chain, path_resolver=resolve)
    actual = layer_cls(NativeMockMaster(), path_resolver=resolve, clock=lambda: now[0])
    expected_events, actual_events = [], []

    def hook_pair(tag):
        return (
            lambda event: expected_events.append((tag, event)),
            lambda event: actual_events.append((tag, event)),
        )

    hooks = [hook_pair(i) for i in range(4)]
    rng = random.Random(136)
    for _ in range(250):
        index, action, address = rng.randrange(4), rng.randrange(7), rng.randrange(4) * 4
        before, after = hooks[index]
        now[0] += 0.5
        if action in (0, 1):
            where = rng.choice((None, "top.r[02]", lambda event: event.value % 2 == 0))
            op = "add_read" if action == 0 else "add_write"
            assert getattr(golden_chain, op)(before, where) is before
            assert getattr(actual, op)(after, where) is after
        elif action in (2, 3):
            op = "remove_read" if action == 2 else "remove_write"
            assert getattr(golden_chain, op)(before) == getattr(actual, op)(after)
        elif action == 4:
            assert golden.read(address, 4) == actual.read(address, 4)
        elif action == 5:
            value = rng.randrange(100)
            golden.write(address, value, 4)
            actual.write(address, value, 4)
        else:
            golden_chain.clear()
            actual.clear()
        assert expected_events == actual_events
        assert len(golden_chain) == len(actual)
        assert bool(golden_chain) == bool(actual)
    with actual.observe() as scope:
        actual.write(0, 123, 4)
        assert actual.read(0, 4) == 123
    report = scope.coverage_report()
    assert report.total_reads == report.total_writes == 1
    assert report.nodes_read == report.nodes_written == frozenset({"top.r0"})


@pytest.mark.parametrize("layer_cls", [NativeObserverChain, PythonObserverChain])
def test_observers_call_python_only_for_registered_operation(layer_cls):
    calls = []

    def resolve(address, op):
        calls.append(op)
        return "top.reg"

    def clock():
        calls.append("clock")
        return 1.0

    chain = layer_cls(NativeMockMaster(), path_resolver=resolve, clock=clock)
    chain.write(0, 3, 4)
    assert chain.read(0, 4) == 3
    assert calls == []
    events = []
    chain.add_read(events.append)
    chain.write(0, 5, 4)
    assert calls == []
    assert chain.read(0, 4) == 5
    assert calls == ["read", "clock"]
    assert events == [observers.Event("top.reg", 0, 5, "read", 1.0)]
    assert chain.remove_read(events.append) is False  # a new bound-method object
    chain.clear()
    with pytest.raises(TypeError):
        chain.add_write(events.append, where=7)


@pytest.mark.parametrize("layer_cls", [NativeObserverChain, PythonObserverChain])
def test_observer_mutation_and_exceptions(layer_cls):
    chain = layer_cls(NativeMockMaster())
    seen = []

    def first(event):
        seen.append("first")
        chain.remove_read(first)

    def second(event):
        seen.append("second")

    chain.add_read(first)
    chain.add_read(second)
    chain.read(0, 4)
    assert seen == ["first"]  # same index semantics as Python list iteration
    chain.read(0, 4)
    assert seen == ["first", "second"]

    def fail(event):
        raise LookupError("observer failure")

    chain.add_write(fail)
    with pytest.raises(LookupError, match="observer failure"):
        chain.write(0, 7, 4)
    chain.clear()
    assert chain.read(0, 4) == 7


def test_full_data_stack_and_cache_policy(tmp_path):
    soc = create(build_database(compile_soc(tmp_path)))
    sim = NativeSimMaster()
    cache = NativeCachingLayer(sim)
    chain = NativeObserverChain(cache)
    recorder = NativeRecordingMaster(chain)
    soc.attach_master(recorder)
    with pytest.raises(NotSupportedError):
        cache.cache_for(0, 10)  # destructive read, even if called by address
    events = []
    chain.add_read(events.append, where="middleware_soc.w1s")
    soc.w1s.write(3)
    cache.cache_for(soc.w1s, 10)
    assert int(soc.w1s.read(raw=True)) == 3
    sim.write(8, 4, 4)
    assert int(soc.w1s.read(raw=True)) == 3
    cache.invalidate_cache(soc.w1s)
    assert int(soc.w1s.read(raw=True)) == 7
    assert [event.value for event in events] == [3, 3, 7]
    assert [event.path for event in events] == ["middleware_soc.w1s"] * 3
    assert recorder.read_many([AccessOp(8, 0, 4)]) == [7]


def test_volatile_cache_policy_from_database(tmp_path):
    from systemrdl import RDLCompiler

    source = tmp_path / "volatile.rdl"
    source.write_text("addrmap top { reg { field { sw=rw; hw=rw; counter; } count[7:0]; } value; };")
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    cache = NativeCachingLayer(NativeMockMaster())
    create(build_database(compiler.elaborate()), master=cache)
    with pytest.raises(NotSupportedError):
        cache.cache_for(0, 1)
