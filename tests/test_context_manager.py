"""
Tests for register context manager functionality
"""

import pytest

from peakrdl_pybind11.masters import MockMaster
from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

# Sample SystemRDL for testing context managers
CONTEXT_MANAGER_RDL = """
addrmap test_soc {
    name = "Test SoC for Context Managers";
    
    reg {
        name = "Control Register";
        field {
            sw = rw;
            hw = r;
        } field1[0:0] = 0;
        
        field {
            sw = rw;
            hw = r;
        } field2[7:1] = 0;
        
        field {
            sw = rw;
            hw = r;
        } field3[8:8] = 0;
    } control @ 0x0000;
    
    reg {
        name = "Status Register";
        field {
            sw = r;
            hw = w;
        } ready[0:0];
    } status @ 0x0004;
};
"""


@pytest.fixture(scope="module")
def soc_module(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("context_manager"), CONTEXT_MANAGER_RDL, "cm_soc")


class TestContextManager:
    """Test register context manager functionality"""

    def test_context_manager_basic(self, soc_module) -> None:
        """Test basic context manager usage"""
        soc = soc_module.create()
        mock = MockMaster()
        soc.attach_master(soc_module.wrap_master(mock))

        # Set initial value
        soc.control.write(0x00)
        assert soc.control.read() == 0x00

        # Use context manager
        with soc.control as reg:
            # Modify value in context
            reg.write(0x15)

            # Cached value should be updated
            assert reg.read() == 0x15

            # But hardware value should not be written yet
            assert mock.read(soc.control.offset, soc.control.width) == 0x00

        # After exiting context, value should be written
        assert soc.control.read() == 0x15
        assert mock.read(soc.control.offset, soc.control.width) == 0x15

        # Test field modification in context
        soc.control.write(0x00)
        with soc.control as reg:
            reg.field1.write(1)
            reg.field2.write(0x7F)
            reg.field3.write(1)

            # field1 = 1 (bit 0), field2 = 0x7F (bits 7:1), field3 = 1 (bit 8)
            expected = 0b1_1111111_1
            assert reg.read() == expected

        # After exit, verify it was written
        assert soc.control.read() == expected

    def test_nested_context_error(self, soc_module) -> None:
        """Test that nested contexts raise an error"""
        soc = soc_module.create()
        soc.attach_master(soc_module.wrap_master(MockMaster()))

        with pytest.raises(RuntimeError, match="already in a context"):
            with soc.control:
                with soc.control:
                    pass
