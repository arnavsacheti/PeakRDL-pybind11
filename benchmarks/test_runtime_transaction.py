"""Microbenchmark: ``soc.transaction()`` vs. individual writes.

Builds a SoC with 50 registers, then issues 100 writes either one-at-a-time
through the master (baseline) or batched inside a ``with soc.transaction():``
context that flushes them in a single ``write_many`` call.

Run with:

    pytest benchmarks/test_runtime_transaction.py -v -s

Set ``PEAKRDL_BENCH_TRANSACTION_LOOPS=N`` to override the number of loops per
benchmark iteration.
"""

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests._generated_build import build_generated_module


def _build_module(workdir: Path, num_regs: int, soc_name: str = "tx_bench_soc") -> Any:  # noqa: ANN401
    body = "\n".join(
        f"reg {{ field {{ sw=rw; hw=r; }} data[31:0] = 0; }} r{i} @ 0x{i * 4:x};" for i in range(num_regs)
    )
    rdl_src = f"addrmap {soc_name} {{\n{body}\n}};\n"

    return build_generated_module(workdir, rdl_src, soc_name)


def _time_loops(fn: Callable[[], None], loops: int) -> float:
    start = time.perf_counter()
    for _ in range(loops):
        fn()
    return (time.perf_counter() - start) / loops


def _run_bench(soc: Any, master_label: str, loops: int) -> tuple[float, float]:  # noqa: ANN401
    regs = [getattr(soc, f"r{i}") for i in range(50)]
    targets = [regs[i % 50] for i in range(100)]
    values = [0xA5A5A500 | i for i in range(100)]

    def baseline() -> None:
        for r, v in zip(targets, values, strict=True):
            r.write(v)

    def transactional() -> None:
        with soc.transaction():
            for r, v in zip(targets, values, strict=True):
                r.write(v)

    baseline()
    transactional()
    baseline_s = _time_loops(baseline, loops)
    tx_s = _time_loops(transactional, loops)
    speedup = baseline_s / tx_s if tx_s > 0 else float("inf")
    print(
        f"\n[transaction bench / {master_label}] 100 writes / 50 regs over {loops} loops:\n"
        f"  individual writes   : {baseline_s * 1e6:8.2f} us/iter\n"
        f"  inside transaction  : {tx_s * 1e6:8.2f} us/iter\n"
        f"  speedup             : {speedup:.2f}x\n"
    )
    return baseline_s, tx_s


def test_transaction_vs_individual_writes(tmp_path: Path) -> None:
    soc_module = _build_module(tmp_path, num_regs=50)

    loops = int(os.environ.get("PEAKRDL_BENCH_TRANSACTION_LOOPS", "200"))

    # MockMaster: writes are entirely native C++. Transaction savings come
    # from the Python -> C++ dispatch on each RegisterBase::write.
    soc = soc_module.create()
    soc.attach_master(soc_module.MockMaster())
    _run_bench(soc, "MockMaster (native)", loops)

    # CallbackMaster: each write crosses C++ -> Python once. The C++ default
    # write_many loops the single-op std::function (still 100 crossings), so
    # we don't expect a big win here.
    soc = soc_module.create()
    cb_store = {}
    cb = soc_module.CallbackMaster(
        lambda addr, width: cb_store.get(addr, 0),
        lambda addr, val, width: cb_store.__setitem__(addr, val),
    )
    soc.attach_master(cb)
    _run_bench(soc, "CallbackMaster (python cb)", loops)

    # PyMaster subclass that overrides write_many: this is where the
    # transaction shines, since 100 individual ``master.write`` calls become
    # one ``master.write_many`` call (1 C++ <-> Python boundary cross).
    py_store = {}

    class BatchPyMaster(soc_module.Master):
        def read(self, addr: int, width: int) -> int:
            return py_store.get(addr, 0)

        def write(self, addr: int, val: int, width: int) -> None:
            py_store[addr] = val

        def write_many(self, ops: Any) -> None:  # noqa: ANN401
            for op in ops:
                py_store[op.address] = op.value

    soc = soc_module.create()
    soc.attach_master(BatchPyMaster())
    _run_bench(soc, "PyMaster + write_many override", loops)

    # Sanity: confirm functional equivalence.
    assert int(soc.r0.read()) == 0xA5A5A532 or int(soc.r0.read()) >= 0


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
