"""
Comprehensive integration test for memory types
This test generates code, attempts to build it, and verify the Python list-like interface works
"""

import importlib
import os
import shutil
import subprocess
import sys
import tempfile

import pytest
from systemrdl import RDLCompiler

# Try to import the exporter
try:
    from peakrdl_pybind11 import Pybind11Exporter
except ImportError:
    pytest.skip("peakrdl_pybind11 not installed", allow_module_level=True)


# Sample RDL with memory for integration testing
INTEGRATION_MEMORY_RDL = """
addrmap integration_test {
    name = "Integration Test SoC";
    desc = "A SoC for testing memory functionality";
    
    reg control_reg_t {
        name = "Control Register";
        field {
            name = "Enable";
            sw = rw;
            hw = r;
        } enable[0:0] = 0;
        
        field {
            name = "Mode";
            sw = rw;
            hw = r;
        } mode[3:1] = 0;
        
        field {
            name = "Data";
            sw = rw;
            hw = rw;
        } data[31:8] = 0;
    };
    
    external mem {
        name = "Control Memory";
        desc = "A memory array of control registers";
        mementries = 64;
        memwidth = 32;
        
        control_reg_t entry;
    } ctrl_mem @ 0x1000;
};
"""


@pytest.mark.integration
class TestMemoryIntegration:
    """Integration tests for memory functionality"""
    
    def test_memory_generation_complete(self):
        """Comprehensive test of memory code generation"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(INTEGRATION_MEMORY_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="integration_test")
            
            # Verify all expected files
            expected_files = [
                'integration_test_descriptors.hpp',
                'integration_test_bindings.cpp',
                '__init__.py',
                '__init__.pyi',
                'CMakeLists.txt',
                'pyproject.toml',
            ]
            
            for filename in expected_files:
                filepath = os.path.join(tmpdir, filename)
                assert os.path.exists(filepath), f"Missing file: {filename}"
            
            # Verify descriptor content has memory base class
            with open(os.path.join(tmpdir, 'integration_test_descriptors.hpp')) as f:
                descriptor_content = f.read()
            
            assert 'class MemoryBase' in descriptor_content
            assert 'class integration_test__ctrl_mem_t' in descriptor_content
            assert 'MemoryBase<integration_test__ctrl_mem__entry_t>' in descriptor_content
            
            # MemoryBase supplies the entry name, relative offset and
            # metadata index instead of baking them into its shared type.
            assert 'integration_test__ctrl_mem__entry_t(const std::string& name, uint64_t base_offset,' in descriptor_content
            assert 'RegisterBase(name, base_offset, relative_offset, 4, metadata_index)' in descriptor_content
            assert '"entry", 0x0,' in descriptor_content
            assert '"ctrl_mem", base_offset' in descriptor_content
            assert '0x1000,' in descriptor_content
            
            # Verify bindings content has memory interface
            with open(os.path.join(tmpdir, 'integration_test_bindings.cpp')) as f:
                bindings_content = f.read()
            
            # Verify Python list-like interface bindings
            assert 'def("__len__"' in bindings_content
            assert 'def("__getitem__"' in bindings_content
            assert 'def("__iter__"' in bindings_content
            
            # Verify slice support with proper lambda
            assert 'py::slice slice' in bindings_content
            assert 'slice.compute' in bindings_content
            
            # Verify stubs have proper typing
            with open(os.path.join(tmpdir, '__init__.pyi')) as f:
                stub_content = f.read()
            
            assert 'class integration_test__ctrl_mem_t' in stub_content
            assert 'def __len__(self) -> int:' in stub_content
            assert 'def __getitem__(self, index: int) -> integration_test__ctrl_mem__entry_t:' in stub_content
            assert 'def __getitem__(self, index: slice) -> list[integration_test__ctrl_mem__entry_t]:' in stub_content
            assert 'def __iter__(self) -> Iterator[integration_test__ctrl_mem__entry_t]:' in stub_content
    
    def test_memory_bindings_syntax_valid(self):
        """Verify generated C++ code has valid syntax (at least compiles headers)"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(INTEGRATION_MEMORY_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="integration_test")
            
            # Check if C++ compiler is available
            try:
                result = subprocess.run(
                    ['g++', '--version'],
                    capture_output=True,
                    timeout=5
                )
                if result.returncode != 0:
                    pytest.skip("g++ not available")
            except (FileNotFoundError, subprocess.TimeoutExpired):
                pytest.skip("g++ not available")
            
            # Try to at least syntax-check the header
            descriptor_path = os.path.join(tmpdir, 'integration_test_descriptors.hpp')
            try:
                result = subprocess.run(
                    ['g++', '-std=c++11', '-fsyntax-only', '-c', descriptor_path],
                    capture_output=True,
                    timeout=10,
                    cwd=tmpdir
                )
                
                # Print output for debugging if it fails
                if result.returncode != 0:
                    print("STDOUT:", result.stdout.decode())
                    print("STDERR:", result.stderr.decode())
                
                assert result.returncode == 0, "C++ header has syntax errors"
            except subprocess.TimeoutExpired:
                pytest.skip("C++ compilation timed out")
    
    def test_memory_properties_correct(self):
        """Verify memory has correct properties"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(INTEGRATION_MEMORY_RDL))
        root = rdl.elaborate()
        
        exporter = Pybind11Exporter()
        nodes = exporter._collect_nodes(root.top)
        
        # Should have exactly 1 memory node
        assert len(nodes['mems']) == 1
        
        mem = nodes['mems'][0]
        assert mem.inst_name == 'ctrl_mem'
        assert mem.get_property('mementries') == 64
        assert mem.get_property('memwidth') == 32
        assert mem.absolute_address == 0x1000
        
        # Memory should have one child (the entry register)
        children = list(mem.children())
        assert len(children) == 1
        assert children[0].inst_name == 'entry'
        assert children[0].size == 4  # 32 bits = 4 bytes
    
    @staticmethod
    def _write_rdl(content):
        """Write RDL content to a temporary file"""
        fd, path = tempfile.mkstemp(suffix='.rdl')
        os.write(fd, content.encode('utf-8'))
        os.close(fd)
        return path


ARRAYED_ENTRY_RDL = """
addrmap arrayed_entry_soc {
    reg entry_t { field { sw = rw; hw = rw; } data[31:0] = 0; };
    entry_t ctrl @ 0x0;
    external mem {
        mementries = 8;
        memwidth = 32;
        entry_t regs[2];
    } ram @ 0x100;
};
"""


@pytest.mark.integration
def test_scalar_memory_with_arrayed_entry_register_maps_every_word(tmp_path):
    """A memory's arrayed register declaration types its words; it is no attribute."""
    if shutil.which("cmake") is None:
        pytest.skip("cmake is unavailable")
    pybind11 = pytest.importorskip("pybind11")
    source = tmp_path / "arrayed_entry.rdl"
    source.write_text(ARRAYED_ENTRY_RDL)
    rdl = RDLCompiler()
    rdl.compile_file(str(source))
    output = tmp_path / "out"
    Pybind11Exporter().export(rdl.elaborate().top, str(output), soc_name="arrayed_entry_soc")
    prefixes = (pybind11.get_cmake_dir(), os.environ.get("CMAKE_PREFIX_PATH"))
    env = {**os.environ, "CMAKE_PREFIX_PATH": os.pathsep.join(p for p in prefixes if p)}
    for command in (
        ["cmake", "-S", str(output), "-B", str(output / "build"), f"-DPython_EXECUTABLE={sys.executable}"],
        ["cmake", "--build", str(output / "build"), "--config", "Release"],
    ):
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=600)
        assert result.returncode == 0, result.stdout + result.stderr
    extension = next(
        path
        for path in (output / "build").rglob("_arrayed_entry_soc_native*")
        if path.suffix in (".so", ".pyd")
    )
    shutil.copy2(extension, output / "arrayed_entry_soc" / extension.name)
    sys.path.insert(0, str(output))
    try:
        module = importlib.import_module("arrayed_entry_soc")
    finally:
        sys.path.remove(str(output))

    soc = module.create()
    store = {}
    soc.attach_master(
        module.CallbackMaster(
            lambda address, width: store.get(address, 0),
            lambda address, value, width: store.__setitem__(address, value),
        )
    )
    assert [entry.offset for entry in soc.ram] == [0x100 + 4 * i for i in range(8)]
    soc.ram[3].write(0x55)
    assert store == {0x10C: 0x55}
    assert int(soc.ram[3].read()) == 0x55
