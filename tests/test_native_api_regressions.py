"""Regressions in the generated (native) module's Python surface.

Every test builds a real generated module through ``tests/_generated_build.py``.
"""

from __future__ import annotations

import gc
import re
import weakref
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.masters.recording_replay import RecordingMaster
from peakrdl_pybind11.runtime.arrays import ArrayView
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

# Native node classes are generated from this test's RDL at runtime.
_Node = Any

RDL = """
addrmap regsoc {
    regfile {
        reg {
            field { sw = rw; hw = r; } enable[0:0] = 0;
            field { sw = rw; hw = r; } mode[3:1] = 0;
        } ctrl @ 0x0;
        reg {
            regwidth = 16;
            field { sw = rw; hw = r; } count[15:0] = 0;
        } narrow @ 0x4;
    } blk @ 0x100;
    reg { field { sw = rw; hw = r; } data[7:0] = 0; } lut[4] @ 0x0;
    external mem { mementries = 4; memwidth = 32; sw = rw; } ram @ 0x200;
    external mem { mementries = 4; memwidth = 32; sw = rw; } banks[2] @ 0x300 += 0x10;
};
"""


@pytest.fixture(scope="module")
def module(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    return build_generated_module(tmp_path_factory.mktemp("native_api"), RDL, "regsoc")


@pytest.fixture
def soc(module: ModuleType) -> _Node:
    soc = module.create()
    soc.attach_master(module.MockMaster())
    return soc


def test_register_repr_reports_width_in_bits(soc: _Node) -> None:
    assert repr(soc.blk.ctrl) == "<Register 'ctrl' @ 0x0100 (32 bits)>"
    assert repr(soc.blk.narrow) == "<Register 'narrow' @ 0x0104 (16 bits)>"


@pytest.fixture
def data_soc(tmp_path: Path) -> _Node:
    rdl = tmp_path / "regsoc.rdl"
    rdl.write_text(RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(rdl))
    return create(build_database(compiler.elaborate()), master=MockMaster())


@pytest.mark.parametrize("backend", ["native", "data"])
@pytest.mark.parametrize(
    "write",
    [
        lambda reg, value: reg.mode.write(value),
        lambda reg, value: reg.modify(mode=value),
        lambda reg, value: reg.write_fields(mode=value),
    ],
    ids=["field.write", "modify", "write_fields"],
)
@pytest.mark.parametrize("value", [8, 9, -1])
def test_out_of_range_field_write_raises_before_the_bus(
    backend: str, write: Callable[[_Node, int], None], value: int, soc: _Node, data_soc: _Node
) -> None:
    root = soc if backend == "native" else data_soc
    reg = root.blk.ctrl
    reg.write(0x1)
    with pytest.raises(ValueError, match=r"mode.*out of range \[0, 7\] \(width=3\)"):
        write(reg, value)
    assert reg.read(raw=True) == 0x1


@pytest.mark.parametrize("backend", ["native", "data"])
def test_in_range_field_writes_still_land(backend: str, soc: _Node, data_soc: _Node) -> None:
    reg = (soc if backend == "native" else data_soc).blk.ctrl
    reg.mode.write(7)
    reg.modify(enable=True)
    assert reg.read(raw=True) == 0b1111


@pytest.mark.parametrize("backend", ["native", "data"])
def test_path_indexing_resolves_like_attribute_access(backend: str, soc: _Node, data_soc: _Node) -> None:
    root = soc if backend == "native" else data_soc
    root["blk.ctrl"].write(0b101)
    assert root.blk.ctrl.read(raw=True) == 0b101
    assert root["blk.ctrl.mode"].read(raw=True) == 0b10
    assert root.blk["ctrl.enable"].read(raw=True) == 1
    root["lut[2]"].write(0x5A)
    assert root.lut[2].read(raw=True) == 0x5A
    assert root["lut[2].data"].read(raw=True) == 0x5A
    assert len(root["lut"]) == 4
    assert root["lut[-1]"].read(raw=True) == root.lut[3].read(raw=True)
    if backend == "native":
        assert list(root["lut.data"].read()) == [0, 0, 0x5A, 0]


@pytest.mark.parametrize("backend", ["native", "data"])
@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("blk.nope", KeyError),
        ("blk.ctrl.mode.nope", KeyError),
        ("blk[0]", KeyError),
        ("attach_master", KeyError),
        ("blk..ctrl", ValueError),
        ("lut[x]", ValueError),
        ("lut[4]", IndexError),
    ],
)
def test_path_indexing_rejects_unknown_or_malformed_paths(
    backend: str, path: str, error: type[Exception], soc: _Node, data_soc: _Node
) -> None:
    root = soc if backend == "native" else data_soc
    with pytest.raises(error, match=re.escape(repr(path))):
        root[path]


@pytest.mark.parametrize("backend", ["native", "data"])
@pytest.mark.parametrize("path", ["ram[0]", "ram[-1]", "banks[0][0]"])
def test_path_indexing_memory_words_never_accesses_the_bus(
    backend: str, path: str, soc: _Node, data_soc: _Node
) -> None:
    root = soc if backend == "native" else data_soc
    master = RecordingMaster(MockMaster())
    root.attach_master(master)
    try:
        with pytest.raises(KeyError, match=re.escape(repr(path))):
            root[path]
    finally:
        assert master.events == []


@pytest.mark.parametrize("backend", ["native", "data"])
@pytest.mark.parametrize(
    "path",
    [
        "lut.nope",
        "lut.data.nope",
        "lut.info",
        "blk.ctrl.info",
        "blk.ctrl.mode.info",
        "blk.ctrl.mode.bits",
    ],
)
def test_path_indexing_only_returns_declared_children(
    backend: str, path: str, soc: _Node, data_soc: _Node
) -> None:
    root = soc if backend == "native" else data_soc
    with pytest.raises(KeyError, match=re.escape(repr(path))):
        root[path]


def test_array_views_belong_to_their_soc(module: ModuleType) -> None:
    first, second = module.create(), module.create()
    first_master, second_master = module.MockMaster(), module.MockMaster()
    first.attach_master(first_master)
    second.attach_master(second_master)
    assert first.lut is first.lut
    assert first.lut is not second.lut
    second.lut[1].write(0x22)
    first.lut[1].write(0x11)
    assert first_master.read(0x4, 4) == 0x11
    assert second_master.read(0x4, 4) == 0x22


def test_array_views_do_not_outlive_their_soc(module: ModuleType) -> None:
    soc = module.create()
    soc.attach_master(module.MockMaster())
    view = soc.lut
    entry = view[2]
    alive = weakref.ref(soc)
    del soc, view
    gc.collect()
    # An entry held by the caller keeps the SoC that owns its storage alive.
    assert alive() is not None
    entry.write(0x33)
    assert entry.read(raw=True) == 0x33
    del entry
    gc.collect()
    assert alive() is None


def test_reload_reattaches_scalar_and_array_children_to_the_same_master(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(module.__file__).parents[1]))
    soc = module.create()
    current = RecordingMaster(MockMaster())
    soc.attach_master(current)
    soc.blk.ctrl.write(0x5)
    soc.lut[2].write(0x22)
    current.events.clear()
    for _ in range(2):
        with pytest.warns(UserWarning, match="stale"):
            soc.reload()
        assert soc.blk.ctrl.read(raw=True) == 0x5
        assert soc.lut[2].read(raw=True) == 0x22
        assert [(event["op"], event["address"]) for event in current.events] == [
            ("read", 0x100),
            ("read", 0x8),
        ]
        current.events.clear()
        replacement = RecordingMaster(MockMaster())
        soc.attach_master(replacement)
        soc.blk.ctrl.write(0x5)
        soc.lut[2].write(0x22)
        assert current.events == []
        assert [(event["op"], event["address"], event["value"]) for event in replacement.events] == [
            ("write", 0x100, 0x5),
            ("write", 0x8, 0x22),
        ]
        replacement.events.clear()
        current = replacement


def test_reload_rebuilds_from_the_generated_package(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``importlib.reload`` finds the package through ``sys.path`` like any import.
    monkeypatch.syspath_prepend(str(Path(module.__file__).parents[1]))
    soc = module.create()
    master = module.MockMaster()
    soc.attach_master(master)
    soc.lut[1].write(0x11)
    soc.blk.ctrl.write(0x5)

    with pytest.warns(UserWarning, match="stale"):
        soc.reload()

    # Bus state survives and the rebuilt tree drives the same master.
    assert soc.lut[1].read(raw=True) == 0x11
    assert soc.blk.ctrl.read(raw=True) == 0x5
    soc.lut[2].write(0x22)
    assert master.read(0x8, 4) == 0x22
    assert soc["lut[2]"].read(raw=True) == 0x22
    assert isinstance(soc.lut, ArrayView)
    with pytest.warns(UserWarning, match="stale"):
        soc.reload()
    assert soc.lut[2].read(raw=True) == 0x22
