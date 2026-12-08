"""
Tests for the skip-readback (write-only) context manager.

Verifies that ``reg.write_only()``:
  (a) does NOT trigger a master read on enter,
  (b) accumulates field writes inside the context,
  (c) flushes a single master write on exit with the accumulated value,
  (d) leaves unspecified bits as 0,
  (e) is mutually exclusive with the regular ``__enter__`` (nested -> error).

Skips only if cmake / pybind11 isn't available; a failed build fails.
"""

import pytest

from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

WO_RDL = """
addrmap wo_soc {
    name = "Write-only context test SoC";
    reg {
        field { sw = rw; hw = r; } enable[0:0] = 0;
        field { sw = rw; hw = r; } start[1:1] = 0;
        field { sw = rw; hw = r; } mode[7:4] = 0;
    } cmd @ 0x0;
};
"""


@pytest.fixture(scope="module")
def mod(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("write_only"), WO_RDL, "wo_soc")


class _CountingMaster:
    """Pure-Python master that counts read/write calls (via wrap_master)."""

    def __init__(self):
        self.store = {}
        self.reads = 0
        self.writes = 0

    def read(self, addr, width):
        self.reads += 1
        return self.store.get(addr, 0)

    def write(self, addr, value, width):
        self.writes += 1
        self.store[addr] = value


class TestWriteOnlyContext:
    def test_skip_readback_and_accumulate(self, mod):
        soc = mod.create()
        cm = _CountingMaster()
        soc.attach_master(mod.wrap_master(cm))

        # Pre-populate "hardware" with garbage. write_only() must NOT read it.
        cm.store[soc.cmd.offset] = 0xDEADBEEF

        # Reset counters after attach (no traffic should have happened, but
        # be defensive).
        cm.reads = 0
        cm.writes = 0

        with soc.cmd.write_only() as reg:
            # (a) no master read on enter
            assert cm.reads == 0
            # (b) field writes accumulate in the cache; no master writes yet
            reg.enable.write(1)
            reg.mode.write(0xA)
            assert cm.writes == 0
            assert cm.reads == 0

        # (c) exactly one master write on exit
        assert cm.writes == 1
        assert cm.reads == 0

        # (d) accumulated value: enable=1 (bit 0), mode=0xA (bits 7:4) ->
        # 0xA1. Unspecified bits (start, upper bits) are 0.
        assert cm.store[soc.cmd.offset] == 0xA1

    def test_nested_with_regular_context_errors(self, mod):
        soc = mod.create()
        cm = _CountingMaster()
        soc.attach_master(mod.wrap_master(cm))

        # write_only inside regular context -> error.
        with pytest.raises(RuntimeError, match="already in a context"):
            with soc.cmd as _reg:
                with soc.cmd.write_only() as _reg2:
                    pass

        # Regular context inside write_only -> error.
        with pytest.raises(RuntimeError, match="already in a context"):
            with soc.cmd.write_only() as _reg:
                with soc.cmd as _reg2:
                    pass

        # Nested write_only -> error.
        with pytest.raises(RuntimeError, match="already in a context"):
            with soc.cmd.write_only() as _reg:
                with soc.cmd.write_only() as _reg2:
                    pass
