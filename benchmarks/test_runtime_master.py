"""Runtime microbenchmark for the batched ``write_many`` / ``read_many``
path on the native ``CallbackMaster``.

The whole point of the batch interface is amortizing the C++ <-> Python
boundary across N ops. We compare:

* 1000 single-op ``write`` calls (the Python lambda is hit 1000 times)
* 1 ``write_many`` call with 1000 ops (the Python batch lambda is hit once)

Skips only if pybind11 / cmake aren't available; a failed build fails.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests._generated_build import build_generated_module

# Same minimal RDL as the integration tests; we don't actually go through
# the register objects here, we drive the master directly.
_BENCH_RDL = """
addrmap bench_soc {
    reg {
        field { sw = rw; hw = r; } data[31:0] = 0;
    } reg_a @ 0x0;
};
"""


@pytest.fixture(scope="module")
def native(tmp_path_factory: pytest.TempPathFactory) -> Any:  # noqa: ANN401
    return build_generated_module(tmp_path_factory.mktemp("bench_master"), _BENCH_RDL, "bench_soc")


N_OPS = 1000


def test_callback_single_op_writes(benchmark: Any, native: Any) -> None:  # noqa: ANN401
    """1000 individual write() calls -> 1000 C++ <-> Python hops."""
    counter = [0]

    def write_cb(addr: int, value: int, width: int) -> None:
        counter[0] += 1

    cb = native.CallbackMaster(lambda a, w: 0, write_cb)

    def run() -> None:
        counter[0] = 0
        for i in range(N_OPS):
            cb.write(i * 4, i, 4)

    benchmark(run)
    assert counter[0] == N_OPS


def test_callback_batched_writes(benchmark: Any, native: Any) -> None:  # noqa: ANN401
    """One write_many() with 1000 ops -> 1 C++ <-> Python hop."""
    counter = [0]
    op_counter = [0]

    def write_many(ops: Any) -> None:  # noqa: ANN401
        counter[0] += 1
        op_counter[0] += len(ops)

    cb = native.CallbackMaster()
    cb.set_write_many(write_many)

    ops = [native.AccessOp(i * 4, i, 4) for i in range(N_OPS)]

    def run() -> None:
        cb.write_many(ops)

    benchmark(run)
    assert counter[0] >= 1  # benchmark runs the body multiple times
    assert op_counter[0] == counter[0] * N_OPS
