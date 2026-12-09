"""Regressions in the generated (native) module's Python surface.

Every test builds a real generated module through ``tests/_generated_build.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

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
