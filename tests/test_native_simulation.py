"""Native simulation uses compiled metadata, not per-access Python nodes."""

import random
from types import SimpleNamespace

import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import (
    AccessOp,
    MockMaster,
    NativeMockMaster,
    NativeRecordingMaster,
    NativeSimMaster,
    SimMaster,
)
from peakrdl_pybind11.masters._middleware import PythonSimMaster
from peakrdl_pybind11.masters._side_effect_model import FieldSideEffect, RegisterSideEffectModel

RDL = """
addrmap middleware_soc {
    reg { field { sw=rw; hw=r; onread=rclr; } f[31:0]; } clear @ 0;
    reg { field { sw=rw; hw=r; onwrite=woclr; } f[31:0]; } w1c @ 4;
    reg { field { sw=rw; hw=r; onwrite=woset; } f[31:0]; } w1s @ 8;
    reg {
        field { sw=rw; hw=r; singlepulse; } pulse[0:0] = 0;
        field { sw=rw; hw=r; onread=rset; } status[7:4];
        field { sw=rw; hw=r; } normal[31:8];
    } mixed @ 12;
};
"""


SWAPPED_RDL = """
addrmap swapped_soc {
    reg { field { sw=rw; hw=r; onwrite=woset; } f[31:0]; } a @ 0;
    reg { field { sw=rw; hw=r; onread=rset; } f[31:0]; } b @ 4;
    reg { field { sw=rw; hw=r; onwrite=wzc; } f[31:0]; } c @ 8;
};
"""


def compile_soc(tmp_path, rdl=RDL):
    source = tmp_path / "middleware.rdl"
    source.write_text(rdl)
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    return compiler.elaborate()


@pytest.mark.parametrize("on_read", [None, "rclr", "rset", "ruser"])
@pytest.mark.parametrize(
    "on_write", [None, "woclr", "wclr", "wzc", "woset", "wset", "wzs", "wuser", "wot", "wzt"]
)
def test_side_effect_sequences_match_python_model(on_read, on_write):
    # Mixed fields exercise unmodeled bits, masking, and post-pass pulses.
    effects = [FieldSideEffect(3, 13, on_read, on_write, False), FieldSideEffect(28, 1, None, None, True)]
    fields = [SimpleNamespace(info=effect) for effect in effects]
    reg = SimpleNamespace(
        info=SimpleNamespace(address=8),
        read=lambda: 0,
        write=lambda value: None,
        first=fields[0],
        second=fields[1],
    )
    soc = SimpleNamespace(reg=reg)
    state = {8: 0xFFFFFFFF}
    reference = SimMaster(state, soc=soc)
    actual = NativeSimMaster(state=state, soc=soc)
    rng = random.Random(136)
    for _ in range(100):
        if rng.randrange(3):
            value = rng.getrandbits(40)
            width = rng.choice((1, 2, 4, 8))
            reference.write(8, value, width)
            actual.write(8, value, width)
        else:
            width = rng.choice((1, 2, 4, 8))
            assert actual.read(8, width) == reference.read(8, width)
    ops = [AccessOp(8, rng.getrandbits(32), 4) for _ in range(12)]
    actual.write_many(ops)
    reference.write_many(ops)
    assert actual.read_many(ops) == reference.read_many(ops)
    assert actual.read(100, 4) == reference.read(100, 4) == 0


def test_full_width_and_reattachment():
    model = RegisterSideEffectModel([FieldSideEffect(0, 64, "rset", "wzc", False)])
    field = SimpleNamespace(info=model.fields[0])
    reg = SimpleNamespace(
        info=SimpleNamespace(address=0), read=lambda: 0, write=lambda value: None, field=field
    )
    actual = NativeSimMaster(soc=SimpleNamespace(reg=reg))
    assert actual.read(0, 8) == 0
    assert actual.read(0, 8) == 2**64 - 1
    actual.attach_soc(SimpleNamespace())
    actual.write(0, 7, 8)
    assert actual.read(0, 8) == 7


@pytest.mark.parametrize("sim_cls", [SimMaster, PythonSimMaster, NativeSimMaster])
def test_data_backend_models_built_from_database(tmp_path, sim_cls):
    db = build_database(compile_soc(tmp_path))
    sim = sim_cls()
    recorder = NativeRecordingMaster(sim)
    soc = create(db, master=recorder)
    assert soc._child_cache == {}  # attachment does not allocate register proxies
    soc.clear.write(0xDEAD)
    assert int(soc.clear.read(raw=True)) == 0xDEAD
    assert int(soc.clear.read(raw=True)) == 0
    soc.w1s.write(0x1234)
    soc.w1s.write(0x2000)
    assert int(soc.w1s.read(raw=True)) == 0x3234
    soc.mixed.write(0x123401)
    assert int(soc.mixed.read(raw=True)) == 0x123400
    assert int(soc.mixed.read(raw=True)) == 0x1234F0
    # Switching the attached model keeps backing memory intact.
    sim.attach_soc(SimpleNamespace())
    sim.write(0, 7, 4)
    assert sim.read(0, 4) == sim.read(0, 4) == 7


@pytest.mark.parametrize("sim_cls", [PythonSimMaster, NativeSimMaster])
def test_reattachment_during_inner_read_keeps_the_write_model(sim_cls):
    # A transport that re-attaches the SoC mid-access must not leave the
    # write applying a destroyed model (PR #144 review).
    model = RegisterSideEffectModel([FieldSideEffect(0, 8, None, "woclr", False)])
    field = SimpleNamespace(info=model.fields[0])
    reg = SimpleNamespace(
        info=SimpleNamespace(address=0), read=lambda: 0, write=lambda value: None, field=field
    )
    sim = None

    class Reattaching(MockMaster):
        armed = False

        def read(self, address, width):
            if self.armed:
                self.armed = False
                sim.attach_soc(SimpleNamespace())  # no side effects from now on
            return super().read(address, width)

    transport = Reattaching()
    sim = sim_cls(transport, soc=SimpleNamespace(reg=reg))
    transport.write(0, 0xFF, 1)
    transport.armed = True
    sim.write(0, 0x0F, 1)  # woclr selected before the read: clears the low nibble
    assert transport.read(0, 1) == 0xF0
    sim.write(0, 0x0F, 1)  # the new SoC has no model at address 0: a plain write
    assert transport.read(0, 1) == 0x0F


def reentrant_sim_trace(sim_cls, socs, seed):
    """One random script whose transport re-attaches different SoCs mid-access."""
    rng = random.Random(seed)
    trace = []

    class Transport(MockMaster):
        def read(self, address, width):
            value = super().read(address, width)
            if rng.random() < 0.3:
                index = rng.randrange(len(socs))
                trace.append(("attach", index))
                sim.attach_soc(socs[index])
            trace.append(("bus-read", address, width, value))
            return value

        def write(self, address, value, width):
            trace.append(("bus-write", address, value, width))
            super().write(address, value, width)

    sim = sim_cls(Transport(), soc=socs[0])
    for _ in range(300):
        address, width = rng.choice((0, 4, 8, 12)), rng.choice((1, 4))
        if rng.randrange(2):
            sim.write(address, rng.getrandbits(32), width)
        else:
            trace.append(("read", address, sim.read(address, width)))
    return trace


def test_reentrant_attachment_matches_python(tmp_path):
    # Every access may re-attach a different SoC from inside the transport.
    socs = [
        create(build_database(compile_soc(tmp_path))),
        create(build_database(compile_soc(tmp_path, SWAPPED_RDL))),
        SimpleNamespace(),
    ]
    for seed in range(8):
        native = reentrant_sim_trace(NativeSimMaster, socs, seed)
        assert native == reentrant_sim_trace(PythonSimMaster, socs, seed)
