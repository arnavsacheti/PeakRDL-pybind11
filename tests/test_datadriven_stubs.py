"""Typed loader and stubs of the build-free backend: written, importable, and type-checked."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from systemrdl import RDLCompiler
from systemrdl.node import RootNode

from peakrdl_pybind11.datadriven import export_datadriven, load_database, write_typed_module
from peakrdl_pybind11.masters import MockMaster
from tests._typecheck import TypeCheckError, pyrefly_errors

RDL = """
enum mode_e { OFF = 0; SLOW = 1; FAST = 2; };
enum state_e { IDLE = 0; BUSY = 1; };
reg ctrl_t {
    field { sw=rw; hw=r; } enable[0:0] = 0;
    field { sw=rw; hw=r; encode = mode_e; } mode[2:1] = 0;
    field { sw=r; hw=w; } status[7:4];
    field { sw=rw; hw=r; } gain[15:8] = 0;
};
reg odd_t {
    field { sw=rw; hw=r; } width[7:0] = 0;
    field { sw=rw; hw=r; } class[15:8] = 0;
    field { sw=r; hw=w; encode = state_e; } state[17:16];
};
reg narrow_t { regwidth = 16; field { sw=rw; hw=r; } lo[7:0] = 0; field { sw=rw; hw=r; } hi[15:8] = 0; };
reg wide_t { regwidth = 64; field { sw=rw; hw=r; } v[63:0] = 0; };
regfile rf_t {
    ctrl_t ctrl @ 0x0;
    narrow_t small @ 0x4;
    ctrl_t regs[2][3] @ 0x10 += 4;
};
mem ram_t { mementries = 64; memwidth = 32; sw = rw; ctrl_t entry; };
addrmap top {
    rf_t blk[4] @ 0x0 += 0x40;
    rf_t grid[2][2] @ 0x100 += 0x40;
    rf_t in @ 0x200;
    odd_t odd @ 0x240;
    wide_t big @ 0x248;
    external ram_t ram @ 0x1000;
    external ram_t banks[2] @ 0x2000 += 0x100;
};
"""

# Type-checked and then run against a mock master: every typed expression is real.
USE = """
import sys

import numpy as np
from numpy.typing import NDArray

import top
from peakrdl_pybind11.datadriven import Field, Node, NodeArray
from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.runtime.values import FieldValue, RegisterValue

if sys.version_info >= (3, 11):
    from typing import TYPE_CHECKING, assert_type
else:
    from typing import TYPE_CHECKING

    def assert_type(value, _type):
        return value

if TYPE_CHECKING:
    from top import (
        top__big_t,
        top__blk__ctrl_array2_t,
        top__blk__ctrl_t,
        top__blk_array1_t,
        top__blk_array2_t,
        top__blk_t,
        top__ram_array1_t,
        top__ram_t,
        top_t,
    )


def check(soc: "top_t") -> None:
    assert_type(soc, "top_t")
    assert_type(soc.blk, "top__blk_array1_t")
    assert_type(soc.blk[3], "top__blk_t")
    assert_type(soc.grid, "top__blk_array2_t")
    assert_type(soc.grid[1], "top__blk_array1_t")
    assert_type(soc.grid[1, 0], "top__blk_t")
    ctrl = soc.blk[3].ctrl
    assert_type(ctrl, "top__blk__ctrl_t")
    assert_type(soc.blk[3].regs[1, 2], "top__blk__ctrl_t")
    assert_type(ctrl.enable, Field)
    ctrl.modify(enable=1, mode=top.mode_e.FAST)
    ctrl.modify(0x100, 0xFF00)
    ctrl.write_fields(gain=7)
    value = ctrl.read()
    assert_type(value, RegisterValue)
    assert_type(ctrl.read(raw=True), int)
    assert_type(ctrl.mode.read(), FieldValue)
    assert value.mode.decoded() == top.mode_e.FAST and value.gain == 7 and value.enable == 1
    assert_type(soc["in"], "top__blk_t")
    soc["in"].small.modify(lo=3, hi=4)
    assert soc["in"].small.read(raw=True) == 0x0403
    soc.odd["class"].write(5)
    assert_type(soc.odd["width"], Field)
    soc.odd.modify(width=9)
    assert soc.odd.read(raw=True) == 0x0509
    assert_type(soc.big, "top__big_t")
    soc.big.write(1 << 63)
    assert soc.big.v.read(raw=True) == 1 << 63
    ram = soc.ram
    assert_type(ram, "top__ram_t")
    ram[0:4] = [1, 2, 3, 4]
    words = ram[0:4]
    assert_type(words, NDArray[np.uint32])
    assert_type(ram.read(1, 2), NDArray[np.uint32])
    assert_type(ram[3], int)
    assert words.dtype == np.uint32 and list(words) == [1, 2, 3, 4]
    assert_type(ram.entry, "top__blk__ctrl_t")
    assert_type(soc.banks, "top__ram_array1_t")
    assert_type(soc.banks[1], "top__ram_t")
    for block in soc.blk:
        assert_type(block, "top__blk_t")


def check_arrays(soc: "top_t") -> None:
    assert_type(soc.blk[1:3], "top__blk_array1_t")
    assert_type(soc.blk[:].ctrl.read(), NDArray[np.uint32])
    assert_type(soc.blk.ctrl.enable.read(), NDArray[np.bool_])
    assert_type(soc.blk.ctrl.gain.read(), NDArray[np.uint32])
    assert_type(soc.grid[:, 0].small.read(), NDArray[np.uint16])
    assert_type(soc.blk.regs[0, 1, 2], "top__blk__ctrl_t")
    assert_type(soc.blk.regs[0], "top__blk__ctrl_array2_t")
    soc.blk[:].ctrl.modify(enable=1, mode=np.array([0, 1, 2, 1]))


if __name__ == "__main__":
    check(top.load(master=MockMaster()))
"""

# Each line must fail type checking with the given pyrefly error code.
# modify() is overloaded ((value, mask) or field keywords): a keyword misuse
# is checked against the keyword overload, a mixed call matches neither.
BAD = {
    "soc.blk[0].ctrl.modify(enabel=1)": "unexpected-keyword",
    "soc.blk[0].ctrl.modify(status=1)": "unexpected-keyword",
    'soc.blk[0].ctrl.modify(enable="1")': "bad-argument-type",
    "soc.blk[0].ctrl.modify(1)": "no-matching-overload",
    "soc.blk[0].ctrl.modify(1, 1, enable=1)": "no-matching-overload",
    'soc.blk[0].ctrl.write_fields(gain="x")': "bad-argument-type",
    "soc.big.modify(v=1, enable=1)": "no-matching-overload",
    "soc.blk[:].ctrl.modify(enabel=1)": "unexpected-keyword",
    "words: int = soc.ram[0:4]": "bad-assignment",
    "soc.ram[0].read()": "missing-attribute",
    "small: top.top__blk__ctrl_t = soc.blk[0].small": "bad-assignment",
}


def compile_rdl(tmp_path: Path, text: str) -> RootNode:
    path = tmp_path / "top.rdl"
    path.write_text(text)
    compiler = RDLCompiler()
    compiler.compile_file(str(path))
    return compiler.elaborate()


def import_file(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_export_writes_a_typed_loader_beside_the_database(tmp_path: Path) -> None:
    out = tmp_path / "out"
    database = export_datadriven(compile_rdl(tmp_path, RDL), out)
    assert sorted(path.name for path in out.iterdir()) == ["registers.npz", "top.py", "top.pyi"]

    top = import_file(out / "top.py")
    assert top.DATABASE == database
    assert [(member.name, member.value) for member in top.mode_e] == [("OFF", 0), ("SLOW", 1), ("FAST", 2)]
    assert [(member.name, member.value) for member in top.state_e] == [("IDLE", 0), ("BUSY", 1)]
    master = MockMaster()
    soc = top.load(master=master)
    soc.blk[2].ctrl.modify(mode=top.mode_e.SLOW)
    assert master.read(soc.blk[2].ctrl.address, 4) == 1 << 1
    assert soc.blk[2].ctrl.mode.read().decoded() == top.mode_e.SLOW


def test_soc_name_and_existing_databases(tmp_path: Path) -> None:
    root = compile_rdl(tmp_path, RDL)
    plain = export_datadriven(root, tmp_path / "plain", gen_pyi=False)
    assert sorted(path.name for path in plain.parent.iterdir()) == ["registers.npz"]

    module = write_typed_module(load_database(plain), plain.parent, soc_name="chip")
    assert module == plain.with_name("chip.py") and module.with_suffix(".pyi").is_file()
    assert import_file(module).load().path == "top"

    named = export_datadriven(root, tmp_path / "named" / "design.npz", soc_name="chip")
    assert sorted(path.name for path in named.parent.iterdir()) == ["chip.py", "chip.pyi", "design.npz"]
    assert import_file(named.with_name("chip.py")).DATABASE == named


def test_export_without_stubs_removes_only_its_own_loader(tmp_path: Path) -> None:
    root = compile_rdl(tmp_path, RDL)
    out = tmp_path / "out"
    export_datadriven(root, out)
    export_datadriven(root, out, gen_pyi=False)
    assert sorted(path.name for path in out.iterdir()) == ["registers.npz"]
    (out / "top.py").write_text("MINE = 1\n")
    export_datadriven(root, out, gen_pyi=False)
    assert (out / "top.py").read_text() == "MINE = 1\n"


def test_export_without_stubs_keeps_a_handwritten_stub(tmp_path: Path) -> None:
    root = compile_rdl(tmp_path, RDL)
    out = tmp_path / "out"
    export_datadriven(root, out)
    (out / "top.pyi").write_text("MINE: int\n")  # Generated loader, user's own stub.
    export_datadriven(root, out, gen_pyi=False)
    assert sorted(path.name for path in out.iterdir()) == ["registers.npz", "top.pyi"]
    assert (out / "top.pyi").read_text() == "MINE: int\n"


def test_modify_stub_has_a_positional_and_a_keyword_overload(tmp_path: Path) -> None:
    out = tmp_path / "out"
    export_datadriven(compile_rdl(tmp_path, RDL), out)
    stub = (out / "top.pyi").read_text()
    assert "    def modify(self, value: int, mask: int, /) -> None: ..." in stub
    assert "    def modify(self, /, *, enable: int = ..., mode: mode_e | int = ..., gain: int = ...) -> None: ..." in stub
    # (value, mask) is never optional, so modify(1) and modify(1, 1, enable=1) match no overload.
    assert "value: int = ..." not in stub and "mask: int = ..." not in stub


def test_stub_types_the_design_and_rejects_mistakes(tmp_path: Path) -> None:
    out = tmp_path / "out"
    export_datadriven(compile_rdl(tmp_path, RDL), out)
    (out / "use.py").write_text(USE)
    lines = ["import top", "soc = top.load()", *BAD]
    (out / "bad.py").write_text("\n".join(lines) + "\n")

    errors = pyrefly_errors([out / "top.pyi", out / "use.py", out / "bad.py"], search_path=[out])

    expected = [TypeCheckError("bad.py", lines.index(line) + 1, code, "") for line, code in BAD.items()]
    assert [error._replace(message="") for error in errors] == expected, errors


def test_typed_expressions_run_against_the_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    export_datadriven(compile_rdl(tmp_path, RDL), out)
    (out / "use.py").write_text(USE)
    monkeypatch.setitem(sys.modules, "top", import_file(out / "top.py"))
    use = import_file(out / "use.py")
    use.check(use.top.load(master=MockMaster()))


def test_stub_size_follows_types_not_instances(tmp_path: Path) -> None:
    def stub(count: int) -> str:
        body = f"rf_t a[{count}] @ 0x0 += 0x100; rf_t b[2][{count}] @ 0x100000 += 0x100;"
        text = "reg r_t { field { sw=rw; hw=r; } f[7:0] = 0; };"
        text += "regfile rf_t { r_t r0 @ 0x0; r_t r1 @ 0x4; r_t r2[16] @ 0x10 += 4; };"
        work = tmp_path / str(count)
        work.mkdir()
        export_datadriven(compile_rdl(work, text + "addrmap top {" + body + "};"), work / "out")
        return (work / "out" / "top.pyi").read_text()

    assert stub(4) == stub(4096)
