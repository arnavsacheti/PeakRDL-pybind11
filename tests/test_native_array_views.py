"""Generated native ArrayView metadata, field discovery and word-write parity (#188)."""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType
from typing import Any

import numpy as np
import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import RegisterDatabase, build_database, create
from peakrdl_pybind11.masters import CallbackMaster
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

SOC_NAME = "array_view_soc"
RDL = """
addrmap array_view_soc {
    reg entry_t {
        field { sw=rw; hw=r; } en[0:0] = 0;
        field { sw=rw; hw=r; } mode[7:4] = 0;
        field { sw=rw; hw=r; } data[31:16] = 0;
    };
    entry_t lut[8] @ 0x100;
    entry_t matrix[2][3] @ 0x200;
};
"""


class Bus:
    def __init__(self) -> None:
        self.memory = {
            address: (i << 16) | ((i & 15) << 4) | (i & 1)
            for base, count in ((0x100, 8), (0x200, 6))
            for i in range(count)
            for address in (base + 4 * i,)
        }
        self.reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, int, int]] = []

    def read(self, address: int, width: int) -> int:
        self.reads.append((address, width))
        return self.memory[address]

    def write(self, address: int, value: int, width: int) -> None:
        self.writes.append((address, value, width))
        self.memory[address] = value


@pytest.fixture(scope="module")
def native_module(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    return build_generated_module(tmp_path_factory.mktemp("native_array_views"), RDL, SOC_NAME)


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> RegisterDatabase:
    path = tmp_path_factory.mktemp("data_array_views") / f"{SOC_NAME}.rdl"
    path.write_text(RDL)
    compiler = RDLCompiler()
    compiler.compile_file(str(path))
    return build_database(compiler.elaborate())


@pytest.fixture(params=["native", "data"])
def bound_soc(
    request: pytest.FixtureRequest, native_module: ModuleType, database: RegisterDatabase
) -> tuple[Any, Bus]:
    bus = Bus()
    if request.param == "native":
        soc = native_module.create()
        soc.attach_master(native_module.CallbackMaster(bus.read, bus.write))
    else:
        soc = create(database, master=CallbackMaster(bus.read, bus.write))
    return soc, bus


@pytest.mark.parametrize(
    "select,shape,strides,address",
    [
        pytest.param(lambda s: s.lut[::2], (4,), (8,), 0x100, id="stepped"),
        pytest.param(lambda s: s.lut[::-2], (4,), (-8,), 0x11C, id="reversed"),
        pytest.param(lambda s: s.matrix[:, 1], (2,), (12,), 0x204, id="column"),
        pytest.param(lambda s: s.matrix[1], (3,), (4,), 0x20C, id="row"),
        pytest.param(lambda s: s.matrix[::-1, ::2], (2, 2), (-12, 8), 0x20C, id="two-axes"),
        pytest.param(lambda s: s.lut[4:5:3], (1,), (12,), 0x110, id="singleton"),
        pytest.param(lambda s: s.lut[4:3:-2], (1,), (-8,), 0x110, id="reverse-singleton"),
        pytest.param(lambda s: s.lut[5:2], (0,), (4,), 0x114, id="empty"),
        pytest.param(lambda s: s.lut[8:8:2], (0,), (8,), 0x120, id="end-empty"),
        pytest.param(lambda s: s.lut[-20::-2], (0,), (-8,), 0xFC, id="reverse-empty"),
        pytest.param(lambda s: s.matrix[2:2, 1], (0,), (12,), 0x21C, id="empty-column"),
        pytest.param(lambda s: s.lut[::2][1::2], (2,), (16,), 0x108, id="chained"),
        pytest.param(lambda s: s.lut[::-1][8:8], (0,), (-4,), 0xFC, id="chained-empty"),
    ],
)
def test_slice_metadata_describes_selected_axes(
    bound_soc: tuple[Any, Bus],
    select: Callable[[Any], Any],
    shape: tuple[int, ...],
    strides: tuple[int, ...],
    address: int,
) -> None:
    soc, bus = bound_soc
    view = select(soc)
    assert view.shape == view.info.shape == shape
    assert view.info.strides == strides
    assert view.stride == strides[-1]
    assert view.info.address == address
    assert bus.reads == bus.writes == []


@pytest.mark.parametrize(
    "select,indices,shape",
    [
        pytest.param(lambda s: s.lut, list(range(8)), (8,), id="whole"),
        pytest.param(lambda s: s.lut[1::2], [1, 3, 5, 7], (4,), id="slice"),
        pytest.param(lambda s: s.matrix[:, 1:], [1, 2, 4, 5], (2, 2), id="matrix"),
        pytest.param(lambda s: s.lut[4:4], [], (0,), id="empty"),
        pytest.param(lambda s: s.matrix[:0], [], (0, 3), id="empty-matrix"),
    ],
)
def test_structured_read_uses_declared_field_dtype_and_values(
    bound_soc: tuple[Any, Bus],
    select: Callable[[Any], Any],
    indices: list[int],
    shape: tuple[int, ...],
) -> None:
    soc, bus = bound_soc
    table = select(soc).structured_read()
    assert table.shape == shape
    assert table.dtype == np.dtype([("en", bool), ("mode", np.uint64), ("data", np.uint64)])
    assert table.reshape(-1).tolist() == [(bool(i & 1), i & 15, i) for i in indices]
    assert len(bus.reads) == len(indices)
    assert bus.writes == []


@pytest.mark.parametrize("value", [1 << 33, (1 << 80) | 0x1234, -1])
@pytest.mark.parametrize("raw", [False, True])
def test_scalar_register_write_masks_before_bus(bound_soc: tuple[Any, Bus], value: int, raw: bool) -> None:
    soc, bus = bound_soc
    soc.lut[0].write(value, raw=raw)
    assert bus.writes == [(0x100, value & 0xFFFF_FFFF, 4)]
    assert bus.reads == []


@pytest.mark.parametrize("batched", [False, True], ids=["element-writes", "write-many"])
@pytest.mark.parametrize("value", [1 << 33, (1 << 80) | 0x1234, -1])
def test_register_array_write_masks_before_bus(
    bound_soc: tuple[Any, Bus], monkeypatch: pytest.MonkeyPatch, value: int, batched: bool
) -> None:
    soc, bus = bound_soc
    if batched and type(soc.lut[0]).__module__.endswith("_native"):
        # Exercise ArrayView's shared-master fast path on real native entries,
        # as well as its usual element.write() fallback.
        monkeypatch.setattr(type(soc.lut[0]), "_master", CallbackMaster(bus.read, bus.write), raising=False)
    soc.lut[0:2] = value
    assert bus.writes == [(0x100, value & 0xFFFF_FFFF, 4), (0x104, value & 0xFFFF_FFFF, 4)]
    assert bus.reads == []


@pytest.mark.parametrize("empty", [False, True], ids=["whole", "empty"])
def test_unknown_projection_raises_at_attribute_access(bound_soc: tuple[Any, Bus], empty: bool) -> None:
    soc, bus = bound_soc
    view = soc.lut[:0] if empty else soc.lut
    with pytest.raises(AttributeError, match="nonexistent"):
        _ = view.nonexistent
    assert not hasattr(view, "nonexistent")
    with pytest.raises(AttributeError, match="nonexistent"):
        _ = view.mode.nonexistent
    assert not hasattr(view.mode, "nonexistent")
    assert bus.reads == bus.writes == []
    assert view.en.read().tolist() == ([] if empty else [False, True] * 4)
    view.mode.write([] if empty else 9)
    if not empty:
        assert view.mode.read().tolist() == [9] * 8
        assert [bus.memory[0x100 + 4 * i] & 1 for i in range(8)] == [0, 1] * 4
