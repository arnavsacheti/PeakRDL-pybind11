"""Run the README's Python examples against a really built module.

Every ```python fence in README.md is executed unless the HTML comment on the
line directly above it opts out:

* ``<!-- readme-test: skip REASON -->`` -- not run (e.g. a design target).
* ``<!-- readme-test: xfail REASON -->`` -- must fail today. Once it runs, the
  test fails so the README label is removed together with the marker.

Blocks run in a scratch directory holding ``chip.rdl``/``input.rdl`` (the RDL
below) and ``out_data`` (its data-backend export), with the native ``MyChip``
package importable. Each block gets a fresh namespace whose ``soc`` is a new
``MyChip`` on a mock master, and ``test_*`` functions a block defines are called
with that ``soc``. Lab transports (``OpenOCDMaster``, ``SSHMaster``) are swapped
for the same mock, whose status and interrupt-state bits read as set, standing
in for hardware that answers.
"""

from __future__ import annotations

import importlib
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

README = Path(__file__).resolve().parents[1] / "README.md"

CHIP_RDL = """
enum BaudRate {
    BAUD_9600 = 0;
    BAUD_19200 = 1;
    BAUD_115200 = 2;
};

enum Parity {
    NONE = 0;
    EVEN = 1;
    ODD = 2;
};

addrmap chip {
    regfile {
        reg {
            field { sw = rw; hw = r; } enable[0:0] = 0;
            field { sw = rw; hw = r; } loopback[1:1] = 0;
            field { sw = rw; hw = r; encode = BaudRate; } baudrate[3:2] = 0;
            field { sw = rw; hw = r; encode = Parity; } parity[5:4] = 0;
        } control @ 0x00;

        reg {
            field { sw = r; hw = w; } tx_ready[0:0] = 0;
            field { sw = r; hw = w; } rx_ready[1:1] = 0;
        } status @ 0x04;

        reg {
            field { sw = rw; hw = rw; } data[7:0] = 0;
        } data @ 0x08;

        reg {
            field { sw = rw; hw = w; intr; onwrite = woclr; } tx_done[0:0] = 0;
            field { sw = rw; hw = w; intr; onwrite = woclr; } rx_done[1:1] = 0;
        } intr_state @ 0x10;

        reg {
            field { sw = rw; hw = r; } tx_done[0:0] = 0;
            field { sw = rw; hw = r; } rx_done[1:1] = 0;
        } intr_enable @ 0x14;

        reg {
            field { sw = w; hw = r; } tx_done[0:0] = 0;
            field { sw = w; hw = r; } rx_done[1:1] = 0;
        } intr_test @ 0x18;
    } uart @ 0x1000;

    external mem {
        mementries = 1024;
        memwidth = 32;
        sw = rw;
        reg {
            field { sw = rw; hw = r; } data[31:0] = 0;
        } word;
    } ram @ 0x10000;
};
"""

# Hardware-driven bits a real UART would raise: status.tx_ready/rx_ready and
# intr_state.tx_done, so the examples' waits complete.
_HW_STATE = {0x1004: 0b11, 0x1010: 0b01}

_MARKER = re.compile(r"<!--\s*readme-test:\s*(skip|xfail)\b\s*(.*?)\s*-->")


@dataclass(frozen=True)
class Block:
    line: int
    code: str
    mode: str  # "run", "skip" or "xfail"
    reason: str


def _readme_blocks() -> list[Block]:
    lines = README.read_text(encoding="utf-8").splitlines()
    blocks: list[Block] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() != "```python":
            i += 1
            continue
        start = i
        i += 1
        body: list[str] = []
        while lines[i].strip() != "```":
            body.append(lines[i])
            i += 1
        i += 1
        marker = _MARKER.fullmatch(lines[start - 1].strip()) if start else None
        mode, reason = (marker.group(1), marker.group(2)) if marker else ("run", "")
        blocks.append(Block(start + 1, "\n".join(body) + "\n", mode, reason))
    return blocks


BLOCKS = _readme_blocks()


def test_readme_python_blocks_compile() -> None:
    """Every fence parses, and every opt-out says why."""
    assert BLOCKS, "README.md has no ```python blocks"
    for block in BLOCKS:
        compile(block.code, f"README.md:{block.line}", "exec")
        assert block.mode == "run" or block.reason, f"README.md:{block.line}: marker needs a reason"


def _bench_master_class() -> type:
    from peakrdl_pybind11.masters import MockMaster

    class BenchMaster(MockMaster):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            for address, value in _HW_STATE.items():
                self.write(address, value, 4)

    return BenchMaster


def _build_native(rdl: Path, out_dir: Path) -> None:
    """Export ``rdl`` as ``MyChip`` and build it in place; skip without a toolchain."""
    if shutil.which("cmake") is None:
        pytest.skip("cmake is unavailable")
    pybind11 = pytest.importorskip("pybind11")
    from systemrdl import RDLCompiler

    from peakrdl_pybind11 import Pybind11Exporter

    rdlc = RDLCompiler()
    rdlc.compile_file(str(rdl))
    Pybind11Exporter().export(rdlc.elaborate(), str(out_dir), soc_name="MyChip", split_bindings=0)

    env = dict(os.environ, pybind11_DIR=pybind11.get_cmake_dir())
    build_dir = out_dir / "build"
    steps = (
        ["cmake", "-S", str(out_dir), "-B", str(build_dir), f"-DPython_EXECUTABLE={sys.executable}"],
        ["cmake", "--build", str(build_dir), "--config", "Release"],
    )
    for step in steps:
        result = subprocess.run(step, capture_output=True, text=True, env=env, timeout=900)
        output = result.stdout + result.stderr
        if result.returncode and "No CMAKE_CXX_COMPILER could be found" in output:
            pytest.skip("no C++ compiler available")
        assert result.returncode == 0, output[-4000:]
    built = [p for p in build_dir.glob("**/_MyChip_native*") if p.is_file()]
    assert built, "cmake produced no _MyChip_native extension"
    for path in built:
        shutil.copy2(path, out_dir / "MyChip" / path.name)


@pytest.fixture(scope="module")
def readme_workdir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Scratch directory with the README's inputs and the built ``MyChip`` importable."""
    from systemrdl import RDLCompiler

    from peakrdl_pybind11.datadriven import export_datadriven

    workdir = tmp_path_factory.mktemp("readme")
    for name in ("chip.rdl", "input.rdl"):
        (workdir / name).write_text(CHIP_RDL, encoding="utf-8")
    native = workdir / "native"
    _build_native(workdir / "chip.rdl", native)
    rdlc = RDLCompiler()
    rdlc.compile_file(str(workdir / "chip.rdl"))
    export_datadriven(rdlc.elaborate(), workdir / "out_data")

    sys.path.insert(0, str(native))
    try:
        yield workdir
    finally:
        sys.path.remove(str(native))
        sys.modules.pop("MyChip", None)
        sys.modules.pop("MyChip._MyChip_native", None)


@pytest.mark.integration
@pytest.mark.parametrize("block", [b for b in BLOCKS if b.mode != "skip"], ids=lambda b: f"README.md:{b.line}")
def test_readme_block_runs(block: Block, readme_workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import peakrdl_pybind11.masters as masters

    bench_master = _bench_master_class()
    monkeypatch.chdir(readme_workdir)
    monkeypatch.setattr(masters, "OpenOCDMaster", bench_master)
    monkeypatch.setattr(masters, "SSHMaster", bench_master)
    soc = importlib.import_module("MyChip").create()
    soc.attach_master(bench_master())
    namespace: dict[str, Any] = {"__name__": "readme_example", "soc": soc}

    def run() -> None:
        exec(compile(block.code, f"README.md:{block.line}", "exec"), namespace)
        for name, value in list(namespace.items()):
            if name.startswith("test_") and callable(value):
                value(soc)

    if block.mode == "run":
        run()
        return
    try:
        run()
    except Exception as exc:
        pytest.xfail(f"{block.reason} ({type(exc).__name__}: {exc})")
    pytest.fail(f"README.md:{block.line} now runs: drop its readme-test xfail marker and label ({block.reason})")
