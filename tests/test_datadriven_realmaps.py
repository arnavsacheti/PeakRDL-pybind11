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

from peakrdl_pybind11.datadriven import Field, build_database, create, load_database
from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.signoff import SignoffAdapter

ROOT = Path(__file__).resolve().parents[1]
MAPS = [
    pytest.param(ROOT / "benchmarks/rdl_files/realistic_mcu.rdl", id="realistic_mcu"),
    pytest.param(ROOT / "test_ot/top_earlgrey.rdl", id="earlgrey"),
]

# Shared named types whose instances the compiler lays out differently: field
# positions/resets per instance, dynamic property assignments, and contents
# placed by the enclosing addrmap's addressing mode, alignment and bit order.
NAMED_TYPES_RDL = """
field f_t { sw=rw; hw=r; };
reg ctrl_t { f_t lo[7:0] = 0x12; f_t hi[15:8] = 0x34; };
reg pair_t { f_t a = 1; f_t b = 0; };
reg nibbles_t { field {sw=rw;hw=r;} a[4]; field {sw=rw;hw=r;} b[4]; };
reg wide_t { regwidth=64; accesswidth=32; field {sw=rw;hw=r;} v[64]; };
regfile rf_t { nibbles_t x; wide_t y; ctrl_t c; };
addrmap packed_t { addressing=compact; rf_t f; nibbles_t direct; };
addrmap aligned_t { addressing=fullalign; msb0; rf_t f; nibbles_t direct; };
addrmap spaced_t { alignment=16; rf_t f; };
addrmap named_types {
    ctrl_t plain;
    ctrl_t tuned;
    tuned.lo->reset = 5;
    tuned.hi->sw = r;
    pair_t pair;
    rf_t blocks[2];
    rf_t changed;
    changed.c.lo->sw = r;
    packed_t packed @ 0x100;
    aligned_t aligned @ 0x200;
    spaced_t spaced @ 0x300;
};
"""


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


@pytest.mark.parametrize("extended_dpa_type_names", [True, False])
def test_shared_named_types_keep_each_instance_layout(tmp_path: Path, extended_dpa_type_names: bool) -> None:
    source = tmp_path / "named_types.rdl"
    source.write_text(NAMED_TYPES_RDL)
    compiler = RDLCompiler(extended_dpa_type_names=extended_dpa_type_names)
    compiler.compile_file(str(source))
    root = compiler.elaborate()
    expected = _reference(root)
    fields = {node.get_path(): node for node in root.top.descendants(unroll=True) if isinstance(node, FieldNode)}

    database = build_database(root)
    soc = create(database)
    assert _observed(soc, database) == expected
    path = tmp_path / "map.npz"
    database.save(path)
    reloaded = load_database(path)
    assert _observed(create(reloaded), reloaded) == expected
    masks = {node.path: node.mask for node in soc.walk(include_fields=True) if isinstance(node, Field)}
    assert masks == {name: ((1 << node.width) - 1) << node.low for name, node in fields.items()}

    adapter = SignoffAdapter(database, MockMaster())
    specs = {
        (int(address), spec.name): (spec.lsb, spec.width, spec.mask, spec.reset)
        for address, group in zip(adapter.addresses, adapter.group_ids, strict=True)
        for spec in adapter.groups[group].fields
    }
    assert specs == {
        (node.parent.absolute_address, node.inst_name): (
            node.low,
            node.width,
            ((1 << node.width) - 1) << node.low,
            node.get_property("reset"),
        )
        for node in fields.values()
    }
