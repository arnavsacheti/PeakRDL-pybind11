"""Nested arrays retain the root-array surface on both generated backends (#186)."""

from __future__ import annotations

import gc
import weakref
from types import ModuleType
from typing import Any

import numpy as np
import pytest
from systemrdl import RDLCompiler
from systemrdl.node import RootNode

from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.runtime.arrays import ArrayView
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

# Native node types are generated from each fixture at runtime.
_Node = Any

FIXTURES = {
    "nested_issue_soc": """
        addrmap nested_issue_soc {
            regfile { reg { field { sw=rw; hw=r; } v[31:0] = 0; } regs[4] @ 0x0; } blk @ 0x100;
        };
    """,
    "nested_parent_soc": """
        reg word_t { field { sw=rw; hw=r; } v[31:0] = 0; };
        regfile leaf_t { word_t regs[2][3] @ 0x10; };
        regfile rf_t {
            word_t regs[2][3] @ 0x0;
            leaf_t child[2] @ 0x40 += 0x40;
        };
        addrmap nested_parent_soc {
            rf_t blk[4] @ 0x100 += 0x100;
            regfile { leaf_t groups[2] @ 0x20 += 0x40; } container @ 0x1000;
            rf_t grid[2][2] @ 0x2000 += 0x100;
            rf_t shared @ 0x3000;
        };
    """,
}

ARRAYS = {
    "nested_issue_soc": [("blk.regs", (4,))],
    "nested_parent_soc": [
        ("blk[1].regs", (2, 3)),
        ("blk[2].regs", (2, 3)),
        ("blk[1].child[1].regs", (2, 3)),
        ("container.groups[1].regs", (2, 3)),
        ("grid[1][0].regs", (2, 3)),
        ("grid[1][0].child[1].regs", (2, 3)),
        ("shared.regs", (2, 3)),
        ("shared.child[0].regs", (2, 3)),
    ],
}


@pytest.fixture(scope="module", params=FIXTURES)
def layout(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> tuple[str, RootNode]:
    name = request.param
    source = tmp_path_factory.mktemp(name) / f"{name}.rdl"
    source.write_text(FIXTURES[name])
    compiler = RDLCompiler()
    compiler.compile_file(str(source))
    return name, compiler.elaborate()


@pytest.fixture(scope="module")
def native_module(layout: tuple[str, RootNode], tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    name, root = layout
    return build_generated_module(tmp_path_factory.mktemp(f"{name}_native"), root.top, name)


@pytest.fixture(params=["native", "data"])
def soc(request: pytest.FixtureRequest, layout: tuple[str, RootNode]) -> _Node:
    if request.param == "data":
        return create(build_database(layout[1]), master=MockMaster())
    module = request.getfixturevalue("native_module")
    result = module.create()
    result.attach_master(module.MockMaster())
    return result


def test_nested_arrays_read_write_and_addresses_match_rdl(soc: _Node, layout: tuple[str, RootNode]) -> None:
    name, root = layout
    for number, (path, shape) in enumerate(ARRAYS[name], 1):
        view = soc[path]
        assert tuple(view.shape) == shape
        values = np.arange(np.prod(shape), dtype=np.uint32).reshape(shape) + number * 0x100
        view[:] = values
        np.testing.assert_array_equal(view.read(), values)
        for index in np.ndindex(shape):
            entry_path = path + "".join(f"[{axis}]" for axis in index)
            expected = root.find_by_path(f"{name}.{entry_path}")
            entry = view[index]
            assert entry is soc[entry_path]
            address = getattr(entry, "address", None)
            if address is None:
                address = entry.offset
            assert address == expected.absolute_address
            assert int(entry.read()) == values[index]
            entry.write(int(values[index]) + 1)
        np.testing.assert_array_equal(view.read(), values + 1)


def test_nested_array_slices_remain_bus_bound(soc: _Node, layout: tuple[str, RootNode]) -> None:
    for path, shape in ARRAYS[layout[0]]:
        view = soc[path]
        view[:] = 0
        selected = view[1:3] if len(shape) == 1 else view[:, 1:3]
        selected[:] = 0x5A
        expected = np.zeros(shape, dtype=np.uint32)
        if len(shape) == 1:
            expected[1:3] = 0x5A
        else:
            expected[:, 1:3] = 0x5A
        np.testing.assert_array_equal(view.read(), expected)
        np.testing.assert_array_equal(selected.read(), np.full(selected.shape, 0x5A))
        last = view[tuple(size - 1 for size in shape)]
        assert last is (view[-1] if len(shape) == 1 else view[-1, -1])


def test_nested_views_are_native_array_views(native_module: ModuleType, layout: tuple[str, RootNode]) -> None:
    first, second = native_module.create(), native_module.create()
    first.attach_master(native_module.MockMaster())
    second.attach_master(native_module.MockMaster())
    native_module._install_array_properties()
    for path, _ in ARRAYS[layout[0]]:
        view = first[path]
        assert isinstance(view, ArrayView)
        assert first[path] is view
        assert second[path] is not view
        view[:] = 0x11
        np.testing.assert_array_equal(second[path].read(), np.zeros(view.shape))


def test_nested_arrays_are_discoverable_and_serializable(
    native_module: ModuleType, layout: tuple[str, RootNode]
) -> None:
    name = layout[0]
    root = native_module.create()
    root.attach_master(native_module.MockMaster())
    discovered = {view.info.path: view for view in root.walk(kind="array")}
    snapshot_values = {}
    for number, (path, shape) in enumerate(ARRAYS[name], 1):
        view = root[path]
        assert discovered[f"{name}.{path}"] is view
        view[:] = number
        for index in np.ndindex(shape):
            snapshot_values[f"{name}.{path}[{','.join(map(str, index))}]"] = number
    snapshot = root.snapshot()
    for path, value in snapshot_values.items():
        assert snapshot[path] == value

    def array_schemas(node: dict[str, Any]) -> list[dict[str, Any]]:
        result = [node] if node["kind"] == "array" else []
        for child in node.get("children", ()):
            result.extend(array_schemas(child))
        if node.get("entry"):
            result.extend(array_schemas(node["entry"]))
        return result

    schemas = array_schemas(root.schema())
    schema_paths = {node["path"] for node in schemas}
    if name == "nested_issue_soc":
        assert f"{name}.blk.regs" in schema_paths
        assert f"{name}.blk.regs[4]" in root.tree()
        assert "0x1" in root.dump()
    else:
        assert f"{name}.blk[0].regs" in schema_paths
        assert f"{name}.container.groups" in schema_paths
        assert f"{name}.container.groups[0].regs" in schema_paths
        assert f"{name}.blk[1].regs[2][3]" in root.tree(show_array_entries=True)


def test_retained_nested_entry_keeps_storage_alive_without_leaking(
    native_module: ModuleType, layout: tuple[str, RootNode]
) -> None:
    root = native_module.create()
    root.attach_master(native_module.MockMaster())
    path, shape = ARRAYS[layout[0]][-1]
    entry = root[path][(0,) * len(shape)]
    alive = weakref.ref(root)
    del root
    gc.collect()
    assert alive() is not None
    entry.write(0x33)
    assert int(entry.read()) == 0x33
    del entry
    gc.collect()
    assert alive() is None
