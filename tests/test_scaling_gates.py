"""Same-run scaling gates in benchmarks/scaling.py catch instance-count growth."""

from __future__ import annotations

import argparse

import pytest

from benchmarks.scaling import check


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
        ("data", "replicated", "import_s", 0.10, 0.12, False),
        ("data", "arrayed", "import_s", 0.10, 0.30, True),
        ("native", "arrayed", "import_s", 0.002, 0.004, False),
        ("native", "arrayed", "import_s", 0.002, 0.2, True),
        ("native", "replicated", "import_s", 0.003, 0.5, True),
    ],
)
def test_fixed_layout_artifact_and_import_growth_fails_the_gate(
    backend: str, shape: str, metric: str, low: float, high: float, grew: bool
) -> None:
    args = argparse.Namespace(
        backend=backend, latency_ratio=1.2, flat_ratio=1.5, regress_ratio=1.5, max_create_s=1.0, max_rss_gb=1.0
    )
    rows = [_row(backend, shape, 1024, **{metric: low}), _row(backend, shape, 1048576, **{metric: high})]
    fails = check(rows, None, args)
    assert [f.split(" grew ")[0] for f in fails] == ([f"{shape}: {metric}"] if grew else [])
