"""Integration test for the C++ MockMaster / CallbackMaster shipped in
every generated module.

Builds a tiny SoC, attaches the native ``MockMaster`` (and then the
native ``CallbackMaster`` with Python callables), and checks that
``reg.write`` / ``reg.read`` round-trip correctly.

Skips only if cmake / pybind11 isn't available; a failed build fails.
"""

import pytest

from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

NATIVE_RDL = """
addrmap nm_soc {
    name = "Native masters integration test";
    reg {
        field { sw = rw; hw = r; } data[31:0] = 0;
    } reg_a @ 0x0;

    reg {
        field { sw = rw; hw = r; } data[31:0] = 0;
    } reg_b @ 0x4;
};
"""


@pytest.fixture(scope="module")
def soc_module(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("native_masters"), NATIVE_RDL, "nm_soc")


class TestNativeMasters:
    def test_native_mock_master_round_trip(self, soc_module):
        soc = soc_module.create()
        # Inline temporary verifies py::keep_alive on attach_master.
        soc.attach_master(soc_module.MockMaster())

        soc.reg_a.write(0xDEADBEEF)
        soc.reg_b.write(0xCAFE)
        assert int(soc.reg_a.read()) == 0xDEADBEEF
        assert int(soc.reg_b.read()) == 0xCAFE

        # MockMaster also exposes a reset that clears the dict-backed store.
        master = soc_module.MockMaster()
        soc.attach_master(master)
        soc.reg_a.write(0x1234)
        assert master.size == 1
        master.reset()
        assert master.size == 0
        assert int(soc.reg_a.read()) == 0  # default after reset

    def test_native_callback_master_round_trip(self, soc_module):
        soc = soc_module.create()
        store = {}
        cb = soc_module.CallbackMaster(
            lambda addr, width: store.get(addr, 0),
            lambda addr, value, width: store.__setitem__(addr, value),
        )
        soc.attach_master(cb)

        soc.reg_a.write(0xAA)
        soc.reg_b.write(0xBB)
        assert int(soc.reg_a.read()) == 0xAA
        assert int(soc.reg_b.read()) == 0xBB
        # The store dict was populated by the C++ -> Python callback hop.
        assert set(store.keys()) == {soc.reg_a.offset, soc.reg_b.offset}

    def test_chip_masters_drive_data_backend_peek(self, soc_module, tmp_path):
        """A generated module's own masters have no ``peek`` method; the
        data backend must still peek side-effect-free registers through them."""
        from systemrdl import RDLCompiler

        from peakrdl_pybind11 import datadriven

        source = tmp_path / "nm.rdl"
        source.write_text(NATIVE_RDL)
        compiler = RDLCompiler()
        compiler.compile_file(str(source))
        database = datadriven.export_datadriven(compiler.elaborate(), tmp_path / "db")
        store = {}
        masters = (
            soc_module.MockMaster(),
            soc_module.CallbackMaster(
                lambda addr, width: store.get(addr, 0),
                lambda addr, value, width: store.__setitem__(addr, value),
            ),
        )
        for master in masters:
            soc = datadriven.load(database, master=master)
            soc.reg_b.write(0xCAFE)
            assert soc.reg_b.peek() == 0xCAFE
            assert soc.reg_b.data.peek(raw=True) == 0xCAFE


class TestNativeMasterBatch:
    """Exercises the batched ``read_many`` / ``write_many`` interface added
    in the master-batch unit. The whole point of this path is amortizing
    the C++ <-> Python boundary, so we also assert the Python callback is
    invoked exactly once for N ops."""

    def test_mock_master_batch_round_trip(self, soc_module):
        master = soc_module.MockMaster()
        ops = [
            soc_module.AccessOp(0x0, 0xAAAA, 4),
            soc_module.AccessOp(0x4, 0xBBBB, 4),
            soc_module.AccessOp(0x8, 0xCCCC, 4),
        ]
        master.write_many(ops)
        assert master.size == 3

        read_ops = [
            soc_module.AccessOp(0x0, 4),
            soc_module.AccessOp(0x4, 4),
            soc_module.AccessOp(0x8, 4),
            soc_module.AccessOp(0x100, 4),  # default-zero
        ]
        values = master.read_many(read_ops)
        assert list(values) == [0xAAAA, 0xBBBB, 0xCCCC, 0]

    def test_callback_master_batch_invoked_once(self, soc_module):
        store: dict[int, int] = {}
        write_calls = 0
        read_calls = 0

        def write_many(ops):
            nonlocal write_calls
            write_calls += 1
            for op in ops:
                store[op.address] = op.value

        def read_many(ops):
            nonlocal read_calls
            read_calls += 1
            return [store.get(op.address, 0) for op in ops]

        cb = soc_module.CallbackMaster()
        cb.set_read_many(read_many)
        cb.set_write_many(write_many)

        write_ops = [soc_module.AccessOp(i * 4, i + 1, 4) for i in range(8)]
        cb.write_many(write_ops)
        assert write_calls == 1
        assert store == {i * 4: i + 1 for i in range(8)}

        read_ops = [soc_module.AccessOp(i * 4, 4) for i in range(8)]
        values = cb.read_many(read_ops)
        assert read_calls == 1
        assert list(values) == [i + 1 for i in range(8)]

    def test_callback_master_batch_falls_back_to_single_op(self, soc_module):
        """If batch callbacks aren't set, read_many/write_many still work by
        looping the per-op callbacks."""
        store: dict[int, int] = {}
        cb = soc_module.CallbackMaster(
            lambda addr, width: store.get(addr, 0),
            lambda addr, value, width: store.__setitem__(addr, value),
        )

        cb.write_many([soc_module.AccessOp(0, 0xDEAD, 4),
                       soc_module.AccessOp(4, 0xBEEF, 4)])
        assert store == {0: 0xDEAD, 4: 0xBEEF}
        values = cb.read_many([soc_module.AccessOp(0, 4),
                               soc_module.AccessOp(4, 4)])
        assert list(values) == [0xDEAD, 0xBEEF]


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
