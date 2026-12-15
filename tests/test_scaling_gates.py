"""Same-run scaling gates in benchmarks/scaling.py catch instance-count growth."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest
from systemrdl import RDLCompiler

from benchmarks.scaling import ARRAY_VIEW_PROBES, check, make_rdl, measure
from peakrdl_pybind11.datadriven import build_database, create
from peakrdl_pybind11.masters import MockMaster


def _row(backend: str, shape: str, n: int, **metrics: float) -> dict:
    row = {"backend": backend, "shape": shape, "n": n, "import_s": 0.1, "create_s": 0.0, "rss_bytes": 50e6}
    row.update(read_us=1.0, write_us=1.0, gen_bytes=1800, export_s=0.01)
    if backend == "native":
        row.update(so_bytes=471424, register_type_codegen_bytes=2741)
    return {**row, **metrics}


@pytest.mark.parametrize(
    "backend,shape,metric,low,high,grew",
    [
        ("data", "arrayed", "gen_bytes", 1700, 1800, False),
        ("data", "arrayed", "gen_bytes", 1700, 5000, True),
        ("data", "replicated", "gen_bytes", 1800, 9000, True),
        ("data", "arrayed", "stub_bytes", 9000, 9000, False),
        ("data", "replicated", "stub_bytes", 9000, 90000, True),
        ("data", "replicated", "stub_s", 0.02, 0.06, False),
        ("data", "arrayed", "stub_s", 0.02, 2.0, True),
        ("data", "replicated", "import_s", 0.10, 0.12, False),
        ("data", "arrayed", "import_s", 0.10, 0.30, True),
        ("native", "arrayed", "import_s", 0.002, 0.004, False),
        ("native", "arrayed", "import_s", 0.002, 0.2, True),
        ("native", "replicated", "import_s", 0.003, 0.5, True),
        # A data-backend array view must not allocate in proportion to the array.
        ("data", "arrayed", "array_view_peak_bytes", 14_600, 14_800, False),
        ("data", "arrayed", "array_view_peak_bytes", 14_600, 8_400_000, True),
        ("data", "replicated", "array_view_peak_bytes", 14_800, 1_000_000, True),
    ],
)
def test_fixed_layout_artifact_and_import_growth_fails_the_gate(
    backend: str, shape: str, metric: str, low: float, high: float, grew: bool
) -> None:
    args = argparse.Namespace(
        backend=backend,
        latency_ratio=1.2,
        flat_ratio=1.5,
        regress_ratio=1.5,
        max_create_s=1.0,
        max_rss_gb=1.0,
    )
    rows = [_row(backend, shape, 1024, **{metric: low}), _row(backend, shape, 1048576, **{metric: high})]
    fails = check(rows, None, args)
    assert [f.split(" grew ")[0] for f in fails] == ([f"{shape}: {metric}"] if grew else [])


@pytest.mark.parametrize("bytes_per_path,grew", [(0, False), (40, True)])
def test_flat_output_outside_schema_must_not_scale_with_instance_paths(
    bytes_per_path: int, grew: bool
) -> None:
    """Shared classes leave ~350 bytes per top-level block (SoC member, binding, stub, layout entry)."""
    args = argparse.Namespace(
        backend="native",
        latency_ratio=1.2,
        flat_ratio=1.5,
        path_elasticity=0.1,
        regress_ratio=1.5,
        max_create_s=1.0,
        max_rss_gb=1.0,
    )
    rows = []
    for n in (1024, 16384):
        codegen = 148_000 + 350 * (n // 64) + bytes_per_path * n
        schema = 3_870 * n
        rows.append(_row("native", "flat", n, gen_bytes=codegen + schema, schema_bytes=schema))
    fails = check(rows, None, args)
    assert any(f.startswith("flat: output outside schema.json") for f in fails) is grew
    assert not any(f.startswith("XPASS") for f in fails)


@pytest.mark.parametrize(
    "shape,n",
    [
        ("arrayed", 64),
        ("arrayed", 1024),
        ("replicated", 1024),
        ("replicated", 2048),
        ("memrich", 70),
        ("memrich", 1030),
    ],
)
def test_array_view_probe_reads_one_element_at_every_size(tmp_path: Path, shape: str, n: int) -> None:
    source, _ = make_rdl(shape, n)
    path = tmp_path / "top.rdl"
    path.write_text(source)
    compiler = RDLCompiler()
    compiler.compile_file(str(path))
    soc = create(build_database(compiler.elaborate()), master=MockMaster())
    view = eval(ARRAY_VIEW_PROBES[shape], {"s": soc})
    assert view.read().shape == (1,)


@pytest.mark.skipif(
    sys.platform == "win32", reason="benchmarks/scaling.py measures RSS via the POSIX resource module"
)
@pytest.mark.parametrize("shape", ["arrayed", "memrich"])
def test_tail_only_maps_skip_array_view_probe(shape: str) -> None:
    result = measure(shape, 32, False, "python", "data")
    assert result["register_count"] == 32
    assert "array_view_read_us" not in result
    assert "array_view_peak_bytes" not in result


@pytest.mark.parametrize("high,grew", [(15.0, False), (40.0, True)])
def test_array_view_latency_must_not_grow_with_the_array(high: float, grew: bool) -> None:
    args = argparse.Namespace(
        backend="data", latency_ratio=1.2, flat_ratio=1.5, regress_ratio=1.5, max_create_s=1.0, max_rss_gb=1.0
    )
    rows = [
        _row("data", "arrayed", 1024, array_view_read_us=14.0, array_view_peak_bytes=14_600),
        _row("data", "arrayed", 1048576, array_view_read_us=high, array_view_peak_bytes=14_600),
    ]
    fails = check(rows, None, args)
    assert [f.split(" ")[:2] for f in fails] == ([["arrayed:", "array_view_read_us"]] if grew else [])
