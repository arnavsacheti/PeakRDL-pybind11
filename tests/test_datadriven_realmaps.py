"""Differential test: the data backend must agree with systemrdl on real register maps.

Walks systemrdl's fully unrolled tree and the data backend's lazy tree and asserts
path, absolute address, register width, field lsb/width/access/side effects, reset,
enum encoding and memory geometry all match, both directly and after an NPZ round trip.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from systemrdl import RDLCompiler
from systemrdl.node import FieldNode, MemNode, RegNode

from peakrdl_pybind11.datadriven import build_database, create, load_database

ROOT = Path(__file__).resolve().parents[1]
MAPS = [
    pytest.param(ROOT / "benchmarks/rdl_files/realistic_mcu.rdl", id="realistic_mcu"),
    pytest.param(ROOT / "test_ot/top_earlgrey.rdl", id="earlgrey"),
]


def _reference(root):  # noqa: ANN001, ANN202
    ref = {}
    for node in root.top.descendants(unroll=True):
        if isinstance(node, RegNode):
            ref[node.get_path()] = ("reg", node.absolute_address, node.get_property("regwidth"))
        elif isinstance(node, MemNode):
            ref[node.get_path()] = (
                "mem",
                node.absolute_address,
                node.get_property("memwidth"),
                node.get_property("mementries"),
                node.is_sw_readable,
                node.is_sw_writable,
            )
        elif isinstance(node, FieldNode):
            onread = node.get_property("onread")
            onwrite = node.get_property("onwrite")
            reset = node.get_property("reset")
            encode = node.get_property("encode")
            ref[node.get_path()] = (
                "field",
                node.parent.absolute_address,
                node.low,
                node.width,
                node.is_sw_readable,
                node.is_sw_writable,
                onread.name if onread is not None else None,
                onwrite.name if onwrite is not None else None,
                reset if isinstance(reset, int) else None,
                {k: int(v) for k, v in encode.__members__.items()} if encode is not None else None,
            )
    return ref


def _observed(soc, database):  # noqa: ANN001, ANN202
    seen = {}
    for node in soc.walk(include_fields=True):
        kind = type(node).__name__
        assert node.path not in seen, f"duplicate path {node.path}"
        if kind == "Register":
            seen[node.path] = ("reg", node.address, node.width)
        elif kind == "Memory":
            seen[node.path] = (
                "mem",
                node.address,
                node.width,
                node.entries,
                node.is_readable,
                node.is_writable,
            )
        else:
            meta = database.type_metadata[node._type.id]
            seen[node.path] = (
                "field",
                node.address,
                node.lsb,
                node.width,
                node.is_readable,
                node.is_writable,
                node.on_read,
                node.on_write,
                meta.get("reset"),
                meta.get("encode"),
            )
    return seen


@pytest.mark.parametrize("rdl", MAPS)
def test_data_backend_matches_systemrdl_on_real_maps(rdl: Path, tmp_path: Path) -> None:
    if not rdl.exists():
        pytest.skip(f"{rdl.name} not generated (see test_ot/README.md)")
    compiler = RDLCompiler()
    compiler.compile_file(str(rdl))
    root = compiler.elaborate()
    expected = _reference(root)

    database = build_database(root)
    assert _observed(create(database), database) == expected

    path = tmp_path / "map.npz"
    database.save(path)
    reloaded = load_database(path)
    assert _observed(create(reloaded), reloaded) == expected

    regs = sum(1 for v in expected.values() if v[0] == "reg")
    assert database.register_count == regs
