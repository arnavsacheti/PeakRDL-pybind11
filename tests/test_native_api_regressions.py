"""Regressions in the generated (native) module's Python surface.

Every test builds a real generated module through ``tests/_generated_build.py``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import MockMaster
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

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
};
"""


@pytest.fixture(scope="module")
def module(tmp_path_factory: pytest.TempPathFactory) -> Any:
    return build_generated_module(tmp_path_factory.mktemp("native_api"), RDL, "regsoc")


@pytest.fixture
def soc(module: Any) -> Any:
    soc = module.create()
    soc.attach_master(module.MockMaster())
    return soc


def test_register_repr_reports_width_in_bits(soc: Any) -> None:
    assert repr(soc.blk.ctrl) == "<Register 'ctrl' @ 0x0100 (32 bits)>"
    assert repr(soc.blk.narrow) == "<Register 'narrow' @ 0x0104 (16 bits)>"


@pytest.fixture
def data_soc(tmp_path: Path) -> Any:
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
    backend: str, write: Any, value: int, soc: Any, data_soc: Any
) -> None:
    root = soc if backend == "native" else data_soc
    reg = root.blk.ctrl
    reg.write(0x1)
    with pytest.raises(ValueError, match=r"mode.*out of range \[0, 7\] \(width=3\)"):
        write(reg, value)
    assert reg.read(raw=True) == 0x1


@pytest.mark.parametrize("backend", ["native", "data"])
def test_in_range_field_writes_still_land(backend: str, soc: Any, data_soc: Any) -> None:
    reg = (soc if backend == "native" else data_soc).blk.ctrl
    reg.mode.write(7)
    reg.modify(enable=True)
    assert reg.read(raw=True) == 0b1111


@pytest.mark.parametrize("backend", ["native", "data"])
def test_path_indexing_resolves_like_attribute_access(backend: str, soc: Any, data_soc: Any) -> None:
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
    backend: str, path: str, error: type[Exception], soc: Any, data_soc: Any
) -> None:
    root = soc if backend == "native" else data_soc
    with pytest.raises(error, match=re.escape(repr(path))):
        root[path]
