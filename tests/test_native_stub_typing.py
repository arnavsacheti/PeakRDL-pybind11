"""The generated native ``.pyi`` stub, checked by a real type checker."""

from __future__ import annotations

from pathlib import Path

from systemrdl import RDLCompiler

from peakrdl_pybind11 import Pybind11Exporter
from tests._typecheck import pyrefly_errors

RDL = """
addrmap stubsoc {
    regfile {
        reg {
            field { sw = rw; hw = r; } enable[0:0] = 0;
            field { sw = rw; hw = r; } mode[3:1] = 0;
        } ctrl @ 0x0;
    } blk @ 0x100;
};
"""

USAGE = """\
from stubsoc import create

soc = create()
soc.blk.ctrl.modify(enable=1, mode=3)
soc.blk.ctrl.modify(1, 1)
soc.blk.ctrl.modify(bogus=1)
"""


def test_register_modify_accepts_its_field_names(tmp_path: Path) -> None:
    rdl = tmp_path / "stubsoc.rdl"
    rdl.write_text(RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(rdl))
    out = tmp_path / "out"
    Pybind11Exporter().export(compiler.elaborate().top, str(out), soc_name="stubsoc")
    usage = tmp_path / "usage.py"
    usage.write_text(USAGE)

    errors = pyrefly_errors([usage], search_path=[out])

    # modify(**fields) and modify(value, mask) type-check; only the unknown field name is rejected.
    assert [(error.file, error.line) for error in errors] == [("usage.py", 6)], errors
    assert "bogus" in errors[0].message
