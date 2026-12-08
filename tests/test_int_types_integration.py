"""
Integration test for RegisterValue and FieldValue with generated modules.

This test generates a complete SoC module and verifies that the typed values
returned by reads carry their metadata and round-trip back into writes.
"""

import pytest

from peakrdl_pybind11.masters import MockMaster
from peakrdl_pybind11.runtime.values import FieldValue, RegisterValue
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration


# Sample SystemRDL for testing
TEST_RDL = """
addrmap test_soc {
    name = "Test SoC";
    
    reg {
        name = "Control Register";
        field {
            sw = rw;
            hw = r;
        } enable[0:0] = 0;
        
        field {
            sw = rw;
            hw = r;
        } mode[3:1] = 0;
        
        field {
            sw = rw;
            hw = r;
        } priority[7:4] = 0;
    } control @ 0x0000;
    
    reg {
        name = "Status Register";
        field {
            sw = r;
            hw = w;
        } ready[0:0] = 0;
        
        field {
            sw = r;
            hw = w;
        } error[1:1] = 0;
    } status @ 0x0004;
    
    reg {
        name = "Data Register";
        field {
            sw = rw;
            hw = r;
        } data[15:0] = 0;
    } data @ 0x0008;
};
"""


@pytest.fixture(scope="module")
def soc_module(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("int_types"), TEST_RDL, "test_soc")


@pytest.fixture
def soc(soc_module):
    soc = soc_module.create()
    soc.attach_master(soc_module.wrap_master(MockMaster()))
    return soc


class TestIntTypesIntegration:
    """Integration tests for RegisterValue and FieldValue"""

    def test_register_read_returns_register_value(self, soc):
        """Test that register.read() returns RegisterValue"""
        soc.control.write(0xAB)

        value = soc.control.read()

        assert isinstance(value, RegisterValue), f"Expected RegisterValue, got {type(value)}"
        assert int(value) == 0xAB
        assert value.address == 0x0000
        assert value.width == 32  # bits

        # Should have fields
        assert hasattr(value, 'enable')
        assert hasattr(value, 'mode')
        assert hasattr(value, 'priority')

    def test_field_read_returns_field_value(self, soc):
        """Test that field.read() returns FieldValue"""
        # enable = 1 (bit 0)
        # mode = 5 (bits 3:1)
        # priority = 0xA (bits 7:4)
        # Combined: 0b1010_101_1 = 0xAB
        soc.control.write(0xAB)

        enable = soc.control.enable.read()
        mode = soc.control.mode.read()
        priority = soc.control.priority.read()

        assert isinstance(enable, FieldValue)
        assert isinstance(mode, FieldValue)
        assert isinstance(priority, FieldValue)

        assert int(enable) == 1
        assert int(mode) == 5
        assert int(priority) == 0xA

        assert enable.lsb == 0
        assert enable.width == 1
        assert mode.lsb == 1
        assert mode.width == 3
        assert priority.lsb == 4
        assert priority.width == 4

    def test_write_with_field_value_does_rmw(self, soc):
        """Test that writing a FieldValue does read-modify-write"""
        # Set initial value: enable=1, mode=3, priority=5
        # 0b0101_011_1 = 0x5B
        soc.control.write(0x5B)
        assert soc.control.read() == 0x5B

        # A FieldValue for mode with new value 7 must only modify bits 3:1.
        soc.control.write(FieldValue(7, lsb=1, width=3))

        # Read back - should be: enable=1, mode=7, priority=5
        # 0b0101_111_1 = 0x5F
        assert int(soc.control.read()) == 0x5F

        assert soc.control.enable.read() == 1
        assert soc.control.mode.read() == 7
        assert soc.control.priority.read() == 5

    def test_write_with_register_value(self, soc):
        """Test that writing a RegisterValue writes the whole word"""
        soc.control.write(RegisterValue(0x12345678, address=0x0000, width=32))

        assert int(soc.control.read()) == 0x12345678

    def test_register_value_field_access(self, soc):
        """Test accessing fields from the RegisterValue returned by read()"""
        soc.control.write(0xAB)

        reg_value = soc.control.read()

        assert reg_value.enable == 1
        assert reg_value.mode == 5
        assert reg_value.priority == 0xA

        assert isinstance(reg_value.enable, FieldValue)
        assert isinstance(reg_value.mode, FieldValue)
        assert isinstance(reg_value.priority, FieldValue)


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
