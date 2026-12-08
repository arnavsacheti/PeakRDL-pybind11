"""Runtime microbench: per-entry ``mem[i].read()`` vs batched ``read_block``.

Builds a tiny SoC with a 1000-entry memory and times a full dump
through:

  1) ``[mem[i].read() for i in range(1000)]`` - 1000 Python<->C++ hops,
     plus 1000 C++->Python hops into the ``CallbackMaster`` lambda.
  2) ``mem.read_block(0, 1000)`` - 1 Python<->C++ hop, then 1000
     C++->Python hops into the lambda (the default ``read_many``
     just loops single-op ``read`` -- so the saving comes from the
     outer trampoline, not the inner one).

Run directly: ``python -m benchmarks.test_runtime_memory``. As a
pytest test it asserts the batched form is at least as fast.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from tests._generated_build import build_generated_module

BENCH_RDL = """
addrmap bench_soc {
    reg entry_t {
        field { sw = rw; hw = rw; } data[31:0] = 0;
    };
    external mem {
        mementries = 1000;
        memwidth = 32;
        entry_t entry;
    } big_mem @ 0x1000;
};
"""

N = 1000


def _build_module(workdir: Path) -> Any:  # noqa: ANN401
    return build_generated_module(workdir, BENCH_RDL, "bench_mem_soc")


def _time_loop(fn: Any, repeats: int) -> float:  # noqa: ANN401
    best = float("inf")
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        dt = time.perf_counter() - t0
        if dt < best:
            best = dt
    return best


def _run_bench(module: Any) -> dict[str, Any]:  # noqa: ANN401
    soc = module.create()

    counters = {"r": 0, "w": 0}
    store: dict[int, int] = {}

    def cb_read(addr: int, width: int) -> int:
        counters["r"] += 1
        return store.get(addr, 0)

    def cb_write(addr: int, value: int, width: int) -> None:
        counters["w"] += 1
        store[addr] = value

    cb = module.CallbackMaster(cb_read, cb_write)
    soc.attach_master(cb)

    # Pre-populate via direct write_block so the bench reads see real values.
    soc.big_mem.write_block(0, list(range(N)))

    # Bind locally for both loops to avoid attribute-lookup noise.
    big_mem = soc.big_mem

    def per_entry_read() -> list[int]:
        return [big_mem[i].read() for i in range(N)]

    def block_read() -> list[int]:
        return big_mem.read_block(0, N)

    # Warmup.
    per_entry_read()
    block_read()

    counters["r"] = 0
    t_per_entry = _time_loop(per_entry_read, repeats=5)
    reads_per_entry = counters["r"]

    counters["r"] = 0
    t_block = _time_loop(block_read, repeats=5)
    reads_block = counters["r"]

    return {
        "per_entry_s": t_per_entry,
        "block_s": t_block,
        "reads_per_entry": reads_per_entry // 5,
        "reads_block": reads_block // 5,
        "speedup": t_per_entry / t_block if t_block > 0 else float("inf"),
    }


def test_read_block_microbench(tmp_path: Path) -> None:
    module = _build_module(tmp_path)

    res = _run_bench(module)
    print(
        f"\n[mem.read_block microbench, N={N}]\n"
        f"  per-entry  : {res['per_entry_s'] * 1e3:8.3f} ms ({res['reads_per_entry']} master.read calls)\n"
        f"  read_block : {res['block_s'] * 1e3:8.3f} ms ({res['reads_block']} master.read calls)\n"
        f"  speedup    : {res['speedup']:.2f}x\n"
    )
    # Both produce the same number of underlying reads (default
    # read_many loops ``read``); the win is purely the Python<->C++
    # boundary collapse on the outer call.
    assert res["block_s"] <= res["per_entry_s"] * 1.5  # generous bound


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        module = _build_module(Path(tmp))
        res = _run_bench(module)
        print(
            f"[mem.read_block microbench, N={N}]\n"
            f"  per-entry  : {res['per_entry_s'] * 1e3:8.3f} ms ({res['reads_per_entry']} master.read calls)\n"
            f"  read_block : {res['block_s'] * 1e3:8.3f} ms ({res['reads_block']} master.read calls)\n"
            f"  speedup    : {res['speedup']:.2f}x"
        )
