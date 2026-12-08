"""End-to-end tests for the per-register ``write_fields`` multi-field write.

Verifies that ``reg.write_fields(field_a=..., field_b=...)`` collapses N
field writes into exactly 1 master read + 1 master write, regardless of N,
and that field-name / writability validation happens at the Python boundary.
"""

import pytest

from peakrdl_pybind11.runtime.errors import AccessError
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

WRITE_FIELDS_RDL = """
addrmap wf_soc {
    name = "write_fields integration test";
    reg {
        field { sw = rw; hw = r; } field_a[3:0] = 0;
        field { sw = rw; hw = r; } field_b[7:4] = 0;
        field { sw = rw; hw = r; } field_c[15:8] = 0;
        field { sw = r;  hw = r; } ro_field[23:16] = 0;
    } reg_multi @ 0x0;
};
"""


@pytest.fixture(scope="module")
def soc_module(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("write_fields"), WRITE_FIELDS_RDL, "wf_soc")


class TestWriteFields:
    def test_single_rmw_for_multi_field_write(self, soc_module):
        soc = soc_module.create()

        store = {}
        reads = [0]
        writes = [0]

        def _read(addr, width):
            reads[0] += 1
            return store.get(addr, 0)

        def _write(addr, value, width):
            writes[0] += 1
            store[addr] = value

        cb = soc_module.CallbackMaster(_read, _write)
        soc.attach_master(cb)

        # Multi-field write: exactly 1 read + 1 write on the master.
        soc.reg_multi.write_fields(field_a=0x5, field_b=0x3, field_c=0xAB)
        assert reads[0] == 1, f"expected 1 read, got {reads[0]}"
        assert writes[0] == 1, f"expected 1 write, got {writes[0]}"

        # Resulting register value: each field placed at its lsb.
        expected = (0x5 << 0) | (0x3 << 4) | (0xAB << 8)
        # +1 read for verification.
        assert int(soc.reg_multi.read()) == expected

    def test_unknown_field_raises_attribute_error(self, soc_module):
        soc = soc_module.create()
        soc.attach_master(soc_module.MockMaster())

        # Per sketch §19, unknown field names in ``write_fields`` /
        # ``modify(**kwargs)`` surface as ``AttributeError`` (with a
        # did-you-mean hint), not ``KeyError``.
        with pytest.raises(AttributeError):
            soc.reg_multi.write_fields(field_a=1, nonexistent=2)

    def test_read_only_field_raises_access_error(self, soc_module):
        soc = soc_module.create()
        master = soc_module.MockMaster()
        soc.attach_master(master)

        # docs/concepts/errors.rst: a write to a read-only field raises
        # ``AccessError("<path> is sw=r")`` before any bus traffic.
        with pytest.raises(AccessError, match=r"reg_multi\.ro_field is sw=r"):
            soc.reg_multi.write_fields(field_a=1, ro_field=1)
        assert master.size == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
