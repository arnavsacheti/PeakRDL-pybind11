"""Integration test for batched memory access (``read_block`` / ``write_block``).

Builds a tiny SoC that contains a memory and verifies the new batched
APIs round-trip against the native ``MockMaster`` and a Python
``CallbackMaster``, plus the bounds-checking error path.

Skips only if cmake / pybind11 isn't available; a failed build fails.
"""

import pytest

from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

MEM_RDL = """
addrmap mb_soc {
    reg entry_t {
        field { sw = rw; hw = rw; } data[31:0] = 0;
    };
    external mem {
        mementries = 64;
        memwidth = 32;
        entry_t entry;
    } data_mem @ 0x1000;
};
"""


@pytest.fixture(scope="module")
def soc_module(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("memory_block"), MEM_RDL, "mb_soc")


class TestMemoryBlock:
    def test_read_block_write_block_round_trip(self, soc_module):
        soc = soc_module.create()
        soc.attach_master(soc_module.MockMaster())

        n = len(soc.data_mem)
        assert n == 64

        values = [(i * 0x01010101) & 0xFFFFFFFF for i in range(n)]
        soc.data_mem.write_block(0, values)

        # Full block read.
        read_back = soc.data_mem.read_block(0, n)
        assert list(read_back) == values

        # Per-entry read agrees (sanity).
        for i in range(n):
            assert int(soc.data_mem[i].read()) == values[i]

        # Partial range.
        assert list(soc.data_mem.read_block(8, 4)) == values[8:12]

        # Partial overwrite leaves rest untouched.
        soc.data_mem.write_block(16, [0xAA, 0xBB, 0xCC])
        again = soc.data_mem.read_block(0, n)
        assert again[15] == values[15]
        assert again[16:19] == [0xAA, 0xBB, 0xCC]
        assert again[19] == values[19]

    def test_read_block_with_callback_master_batches(self, soc_module):
        """Each entry still hops Python via CallbackMaster's default
        ``read_many`` (loops ``read``), but the call shape -- one
        Python-level method invocation on the memory -- exercises the
        batched plumbing end-to-end."""
        soc = soc_module.create()
        store = {}
        cb = soc_module.CallbackMaster(
            lambda addr, width: store.get(addr, 0),
            lambda addr, value, width: store.__setitem__(addr, value),
        )
        soc.attach_master(cb)

        soc.data_mem.write_block(0, [i + 1 for i in range(8)])
        assert list(soc.data_mem.read_block(0, 8)) == [i + 1 for i in range(8)]

    def test_bounds_checking(self, soc_module):
        soc = soc_module.create()
        soc.attach_master(soc_module.MockMaster())

        n = len(soc.data_mem)

        # Past end on read.
        with pytest.raises((IndexError, ValueError, RuntimeError, OverflowError)) as exc:
            soc.data_mem.read_block(n - 2, 5)
        assert "out of range" in str(exc.value).lower() or isinstance(
            exc.value, (IndexError, ValueError)
        )

        # Length mismatch / out of range on write.
        with pytest.raises((IndexError, ValueError, RuntimeError, OverflowError)):
            soc.data_mem.write_block(n - 1, [0, 1, 2])
