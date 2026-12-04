"""
Basic tests for PeakRDL-pybind11 exporter
"""

import ast
import json
import os
import re
import tempfile
from pathlib import Path

import pytest
from systemrdl import RDLCompiler

# Try to import the exporter
try:
    from peakrdl_pybind11 import Pybind11Exporter
except ImportError:
    pytest.skip("peakrdl_pybind11 not installed", allow_module_level=True)


# Sample SystemRDL for testing
SIMPLE_RDL = """
addrmap simple_soc {
    name = "Simple SoC";
    desc = "A simple SoC for testing";
    
    reg {
        name = "Control Register";
        field {
            sw = rw;
            hw = r;
        } enable[0:0];
        
        field {
            sw = rw;
            hw = r;
        } mode[2:1];
    } control @ 0x0000;
    
    reg {
        name = "Status Register";
        field {
            sw = r;
            hw = w;
        } ready[0:0];
        
        field {
            sw = r;
            hw = w;
        } error[1:1];
    } status @ 0x0004;
};
"""


NAMED_TYPES_RDL = """
reg channel_ctrl {
    field { sw = rw; hw = r; } enable[0:0];
};

regfile channel_regs {
    channel_ctrl ctrl @ 0x0;
};

addrmap named_types_soc {
    channel_regs channel_a @ 0x0000;
    channel_regs channel_b @ 0x1000;
    channel_regs channels[2] @ 0x2000;
};
"""


SCOPED_NAMED_TYPES_RDL = """
regfile left_block {
    reg rr { field { sw = rw; hw = r; } f[0:0]; } left_reg @ 0x0;
};

regfile right_block {
    reg rr { field { sw = rw; hw = r; } g[0:0]; } right_reg @ 0x0;
};

addrmap scoped_types_soc {
    left_block left @ 0x0000;
    right_block right @ 0x1000;
};
"""


COLLIDING_NAMED_TYPES_RDL = """
reg range { field { sw = rw; hw = r; } value[0:0]; };

addrmap collision_soc {
    range range_reg @ 0x0;
};
"""


class TestExporter:
    """Test the Pybind11Exporter"""
    
    def test_basic_export(self):
        """Test basic export functionality"""
        # Compile SystemRDL
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        # Create temporary output directory
        with tempfile.TemporaryDirectory() as tmpdir:
            # Export
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="simple_soc")
            
            # Verify expected files were created. The Python wrapper is also
            # written into a {soc_name}/ subdir so the wheel installs as a
            # proper package; root-level copies are kept for back-compat.
            expected_files = [
                'simple_soc_descriptors.hpp',
                'simple_soc_bindings.cpp',
                '__init__.py',
                'simple_soc/__init__.py',
                'CMakeLists.txt',
                'pyproject.toml',
                '__init__.pyi',
                'simple_soc/__init__.pyi',
            ]

            for filename in expected_files:
                filepath = os.path.join(tmpdir, filename)
                assert os.path.exists(filepath), f"Expected file not found: {filename}"

                # Verify files are not empty
                assert os.path.getsize(filepath) > 0, f"File is empty: {filename}"
    
    def test_custom_soc_name(self):
        """Test export with custom SoC name"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="custom_name")
            
            # Verify files use custom name
            assert os.path.exists(os.path.join(tmpdir, 'custom_name_descriptors.hpp'))
            assert os.path.exists(os.path.join(tmpdir, 'custom_name_bindings.cpp'))
    
    def test_custom_soc_version(self):
        """Test export with custom SoC version"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="test_soc", soc_version="2.0.1")
            
            # Verify pyproject.toml uses custom version
            with open(os.path.join(tmpdir, 'pyproject.toml'), 'r') as f:
                content = f.read()
            
            assert 'version = "2.0.1"' in content
    
    def test_default_soc_version(self):
        """Test export with default SoC version"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="test_soc")
            
            # Verify pyproject.toml uses default version 0.1.0
            with open(os.path.join(tmpdir, 'pyproject.toml'), 'r') as f:
                content = f.read()
            
            assert 'version = "0.1.0"' in content
    
    def test_no_pyi_generation(self):
        """Test export without .pyi stub generation"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="test_soc", gen_pyi=False)
            
            # Verify .pyi file was not created
            assert not os.path.exists(os.path.join(tmpdir, '__init__.pyi'))
            assert not os.path.exists(os.path.join(tmpdir, 'test_soc', '__init__.pyi'))

    def test_named_rdl_definitions_generate_reusable_protocols(self):
        """Named RDL definitions become path-independent stub protocols."""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(NAMED_TYPES_RDL))
        root = rdl.elaborate()

        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="named_types_soc")

            with open(os.path.join(tmpdir, "named_types_soc", "__init__.pyi"), encoding="utf-8") as f:
                stubs = f.read()

        assert "class ChannelRegs(Protocol):" in stubs
        assert "class ChannelCtrl(_NamedRegisterProtocol, Protocol):" in stubs
        # Protocol members must be read-only so concrete mutable descriptor
        # attributes can satisfy the reusable structural type covariantly.
        tree = ast.parse(stubs)
        classes = {
            statement.name: statement
            for statement in tree.body
            if isinstance(statement, ast.ClassDef)
        }

        def property_returns(class_name: str) -> dict[str, str]:
            result = {}
            for statement in classes[class_name].body:
                if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    for decorator in statement.decorator_list
                ):
                    continue
                assert statement.returns is not None
                result[statement.name] = ast.unparse(statement.returns)
            return result

        assert property_returns("ChannelRegs") == {
            "name": "str",
            "offset": "int",
            "ctrl": "ChannelCtrl",
        }
        assert property_returns("ChannelCtrl")["enable"] == "FieldBase"
        assert "def read(self) -> RegisterInt:" in stubs
        assert "def write(self, value: int, *, raw: bool = ...) -> None:" in stubs
        register_protocol_methods = {
            statement.name
            for statement in classes["_NamedRegisterProtocol"].body
            if isinstance(statement, ast.FunctionDef)
        }
        assert {"read", "write", "modify", "write_only"} <= register_protocol_methods
        assert "write_fields" not in register_protocol_methods
        assert "channel_a: ChannelRegs" in stubs
        assert "channel_b: ChannelRegs" in stubs
        # Array members retain their existing wrapper surface, rather than
        # being incorrectly narrowed to one scalar entry protocol.
        named_soc_properties = property_returns("NamedTypesSoc")
        assert re.fullmatch(r"\w+_array_t", named_soc_properties["channels"])
        assert named_soc_properties["channels"] != "ChannelRegs"
        typed_dict_names = [name for name in classes if name.endswith("_Fields")]
        assert len(typed_dict_names) == len(set(typed_dict_names))
        # The generated stub itself must remain valid Python syntax.
        ast.parse(stubs)

    def test_scoped_named_definitions_do_not_share_a_protocol(self):
        """Identical local type names must remain distinct definitions."""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SCOPED_NAMED_TYPES_RDL))
        root = rdl.elaborate()

        with tempfile.TemporaryDirectory() as tmpdir:
            Pybind11Exporter().export(root.top, tmpdir, soc_name="scoped_types_soc")
            stubs = open(os.path.join(tmpdir, "scoped_types_soc", "__init__.pyi"), encoding="utf-8").read()

        tree = ast.parse(stubs)
        classes = [statement for statement in tree.body if isinstance(statement, ast.ClassDef)]
        rr_protocols = [cls for cls in classes if cls.name.startswith("Rr")]
        assert len(rr_protocols) == 2
        properties = {
            cls.name: {
                member.name
                for member in cls.body
                if isinstance(member, ast.FunctionDef)
                and any(isinstance(d, ast.Name) and d.id == "property" for d in member.decorator_list)
            }
            for cls in rr_protocols
        }
        assert {frozenset(names) for names in properties.values()} == {frozenset({"f"}), frozenset({"g"})}

    def test_named_type_protocols_do_not_shadow_stub_symbols(self):
        """Generated protocol names avoid public/imported stub identifiers."""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(COLLIDING_NAMED_TYPES_RDL))
        root = rdl.elaborate()

        with tempfile.TemporaryDirectory() as tmpdir:
            Pybind11Exporter().export(root.top, tmpdir, soc_name="collision_soc")
            stubs = open(os.path.join(tmpdir, "collision_soc", "__init__.pyi"), encoding="utf-8").read()

        tree = ast.parse(stubs)
        names = [statement.name for statement in tree.body if isinstance(statement, ast.ClassDef)]
        assert names.count("Range") == 1
        assert "Range2" in names
    
    def test_generated_header_content(self):
        """Test that generated header contains expected content"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="test_soc")
            
            # Read generated header
            with open(os.path.join(tmpdir, 'test_soc_descriptors.hpp')) as f:
                content = f.read()
            
            # Verify key elements are present
            assert 'namespace test_soc' in content
            assert 'class Master' in content
            assert 'class RegisterBase' in content
            assert 'class FieldBase' in content
    
    def test_generated_bindings_content(self):
        """Test that generated bindings contain expected content"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            exporter.export(root.top, tmpdir, soc_name="test_soc")
            
            # Read generated bindings
            with open(os.path.join(tmpdir, 'test_soc_bindings.cpp')) as f:
                content = f.read()
            
            # Verify key elements are present
            assert '#include <pybind11/pybind11.h>' in content
            assert 'PYBIND11_MODULE' in content
    
    def test_split_bindings(self):
        """Test that bindings are split when register count exceeds threshold"""
        # Create a large RDL with many registers
        rdl_content = "addrmap large_soc {\n"
        for i in range(10):
            rdl_content += f"""
    reg {{
        field {{
            sw = rw;
            hw = r;
        }} field{i}[7:0];
    }} reg{i} @ 0x{i*4:04x};
"""
        rdl_content += "};\n"
        
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(rdl_content))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            # Split when more than 5 registers (we have 10, so should split into 2 chunks)
            exporter.export(root.top, tmpdir, soc_name="large_soc", split_bindings=5)
            
            # Verify main bindings file exists
            assert os.path.exists(os.path.join(tmpdir, 'large_soc_bindings.cpp'))
            
            # Verify chunk files exist (should have 2 chunks: 0-4 and 5-9)
            assert os.path.exists(os.path.join(tmpdir, 'large_soc_bindings_0.cpp'))
            assert os.path.exists(os.path.join(tmpdir, 'large_soc_bindings_1.cpp'))
            
            # Read main bindings file
            with open(os.path.join(tmpdir, 'large_soc_bindings.cpp')) as f:
                main_content = f.read()
            
            # Verify it has forward declarations and calls to chunk functions
            assert 'bind_registers_chunk_0' in main_content
            assert 'bind_registers_chunk_1' in main_content
            
            # Read chunk file
            with open(os.path.join(tmpdir, 'large_soc_bindings_0.cpp')) as f:
                chunk_content = f.read()
            
            # Verify chunk has register bindings
            assert 'void bind_registers_chunk_0' in chunk_content
            assert '#include <pybind11/pybind11.h>' in chunk_content
            
            # Verify CMakeLists.txt includes all source files
            with open(os.path.join(tmpdir, 'CMakeLists.txt')) as f:
                cmake_content = f.read()
            
            assert 'large_soc_bindings.cpp' in cmake_content
            assert 'large_soc_bindings_0.cpp' in cmake_content
            assert 'large_soc_bindings_1.cpp' in cmake_content
    
    def test_hierarchical_split_bindings(self):
        """Test that bindings are split by hierarchy (addrmap/regfile)"""
        # Create RDL with hierarchical structure
        rdl_content = """
addrmap hierarchical_soc {
    regfile peripheral1 {
        reg {
            field { sw = rw; hw = r; } data[7:0];
        } reg0 @ 0x00;
        
        reg {
            field { sw = rw; hw = r; } data[7:0];
        } reg1 @ 0x04;
    } peripheral1 @ 0x0000;
    
    regfile peripheral2 {
        reg {
            field { sw = rw; hw = r; } data[7:0];
        } reg2 @ 0x00;
        
        reg {
            field { sw = rw; hw = r; } data[7:0];
        } reg3 @ 0x04;
    } peripheral2 @ 0x1000;
};
"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(rdl_content))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            # Enable hierarchical splitting
            exporter.export(root.top, tmpdir, soc_name="hierarchical_soc", split_by_hierarchy=True)
            
            # Verify main bindings file exists
            assert os.path.exists(os.path.join(tmpdir, 'hierarchical_soc_bindings.cpp'))
            
            # All four registers share one structural type, so only the
            # first hierarchy group needs a register-binding chunk.
            assert os.path.exists(os.path.join(tmpdir, 'hierarchical_soc_bindings_0.cpp'))
            assert not os.path.exists(os.path.join(tmpdir, 'hierarchical_soc_bindings_1.cpp'))
            
            # Read main bindings file
            with open(os.path.join(tmpdir, 'hierarchical_soc_bindings.cpp')) as f:
                main_content = f.read()
            
            # Verify it has forward declarations and calls to chunk functions
            assert 'bind_registers_chunk_0' in main_content
            assert 'bind_registers_chunk_1' not in main_content
            
            # Read chunk file and verify it has register bindings
            with open(os.path.join(tmpdir, 'hierarchical_soc_bindings_0.cpp')) as f:
                chunk_content = f.read()
            
            assert 'void bind_registers_chunk_0' in chunk_content
            
            # Verify CMakeLists.txt includes all source files
            with open(os.path.join(tmpdir, 'CMakeLists.txt')) as f:
                cmake_content = f.read()
            
            assert 'hierarchical_soc_bindings.cpp' in cmake_content
            assert 'hierarchical_soc_bindings_0.cpp' in cmake_content
            assert 'hierarchical_soc_bindings_1.cpp' not in cmake_content
    
    def test_no_split_bindings(self):
        """Test that bindings are not split when below threshold"""
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            # With split_bindings=100, our 2 registers shouldn't trigger splitting
            exporter.export(root.top, tmpdir, soc_name="test_soc", split_bindings=100)
            
            # Verify only main bindings file exists
            assert os.path.exists(os.path.join(tmpdir, 'test_soc_bindings.cpp'))
            
            # Verify no chunk files exist
            assert not os.path.exists(os.path.join(tmpdir, 'test_soc_bindings_0.cpp'))
            
            # Read bindings file and verify it's not using split mode
            with open(os.path.join(tmpdir, 'test_soc_bindings.cpp')) as f:
                content = f.read()
            
            assert 'bind_registers_chunk' not in content
            assert 'PYBIND11_MODULE' in content
    
    def test_disable_split_bindings(self):
        """Test that split_bindings=0 disables splitting"""
        # Create RDL with many registers
        rdl_content = "addrmap large_soc {\n"
        for i in range(200):
            rdl_content += f"""
    reg {{
        field {{
            sw = rw;
        }} field{i}[7:0];
    }} reg{i} @ 0x{i*4:04x};
"""
        rdl_content += "};\n"
        
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(rdl_content))
        root = rdl.elaborate()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            exporter = Pybind11Exporter()
            # Disable splitting with split_bindings=0
            exporter.export(root.top, tmpdir, soc_name="large_soc", split_bindings=0)
            
            # Verify only main bindings file exists
            assert os.path.exists(os.path.join(tmpdir, 'large_soc_bindings.cpp'))
            
            # Verify no chunk files exist
            assert not os.path.exists(os.path.join(tmpdir, 'large_soc_bindings_0.cpp'))
    
    def test_native_masters_emitted(self):
        """Generated header + bindings expose the C++ MockMaster / CallbackMaster.

        These ship inside every generated module so callers can do
        ``soc.attach_master(my_soc.MockMaster())`` and stay entirely in
        C++ on the read/write hot path. Regression test for the
        descriptor classes + pybind11 bindings + .pyi stub all moving
        together.
        """
        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()

        with tempfile.TemporaryDirectory() as tmpdir:
            Pybind11Exporter().export(root.top, tmpdir, soc_name="test_soc")

            with open(os.path.join(tmpdir, 'test_soc_descriptors.hpp')) as f:
                hdr = f.read()
            assert 'class MockMaster : public Master' in hdr
            assert 'class CallbackMaster : public Master' in hdr
            assert '<utility>' in hdr  # required for std::move in CallbackMaster

            with open(os.path.join(tmpdir, 'test_soc_bindings.cpp')) as f:
                bindings = f.read()
            assert 'py::class_<MockMaster, Master>(m, "MockMaster"' in bindings
            assert 'py::class_<CallbackMaster, Master>(m, "CallbackMaster"' in bindings
            assert 'set_read' in bindings
            assert 'set_write' in bindings

            with open(os.path.join(tmpdir, '__init__.pyi')) as f:
                stubs = f.read()
            assert 'class MockMaster(Master):' in stubs
            assert 'class CallbackMaster(Master):' in stubs
            assert 'Callable[[int, int], int]' in stubs
            assert 'Callable[[int, int, int], None]' in stubs

    def test_field_write_stub_annotates_range(self):
        """Per-field ``write`` stubs declare ``Annotated[int, Range(0, max)]``.

        Renders ``stubs.pyi.jinja`` directly (bypassing the plugin's
        post-process) so the assertion targets the template change alone.
        ``SIMPLE_RDL`` has ``enable[0:0]`` (width=1 -> max=1) and
        ``mode[2:1]`` (width=2 -> max=3); both must appear.
        """
        from jinja2 import Environment, PackageLoader, select_autoescape

        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(SIMPLE_RDL))
        root = rdl.elaborate()

        exporter = Pybind11Exporter()
        nodes = exporter._collect_nodes(root.top)

        env = Environment(
            loader=PackageLoader("peakrdl_pybind11", "templates"),
            autoescape=select_autoescape(),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        env.filters["pybind_name"] = exporter._pybind_name_from_node
        env.filters["register_type"] = exporter._register_type_name
        env.filters["safe_id"] = exporter._sanitize_identifier
        env.filters["named_type"] = exporter._named_type_for_node
        env.filters["members"] = exporter._members_for_node
        env.filters["field_encode_members"] = exporter._field_encode_members_for_node
        template = env.get_template("stubs.pyi.jinja")
        rendered = template.render(
            soc_name="simple_soc",
            top_node=root.top,
            nodes=nodes,
        )

        # The Range marker class must be defined for the annotation to resolve.
        assert "class Range:" in rendered
        # Annotated must be imported.
        assert "Annotated" in rendered
        # enable[0:0] -> width 1 -> max 1
        assert "Annotated[int, Range(0, 1)]" in rendered
        # mode[2:1] -> width 2 -> max 3
        assert "Annotated[int, Range(0, 3)]" in rendered
        # FieldBase.write must stay unconstrained (plain ``int``).
        assert "def write(self, value: int, *, raw: bool = ...) -> None:" in rendered

    def test_write_fields_stub_uses_unpack_typeddict(self) -> None:
        """Per-register ``write_fields`` declares ``**fields: Unpack[_<reg>_Fields]``.

        Renders ``stubs.pyi.jinja`` directly (no C++ build) and asserts the
        TypedDict + Unpack signature land for a register with 3 fields.
        """
        from jinja2 import Environment, PackageLoader, select_autoescape

        rdl_src = """
        addrmap unpack_soc {
            reg {
                field { sw = rw; hw = r; } enable[0:0];
                field { sw = rw; hw = r; } mode[2:1];
                field { sw = rw; hw = r; } prio[7:4];
            } control @ 0x0000;
        };
        """

        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(rdl_src))
        root = rdl.elaborate()

        exporter = Pybind11Exporter()
        nodes = exporter._collect_nodes(root.top)

        env = Environment(
            loader=PackageLoader("peakrdl_pybind11", "templates"),
            autoescape=select_autoescape(),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        env.filters["pybind_name"] = exporter._pybind_name_from_node
        env.filters["register_type"] = exporter._register_type_name
        env.filters["safe_id"] = exporter._sanitize_identifier
        env.filters["named_type"] = exporter._named_type_for_node
        env.filters["members"] = exporter._members_for_node
        env.filters["field_encode_members"] = exporter._field_encode_members_for_node
        template = env.get_template("stubs.pyi.jinja")
        rendered = template.render(
            soc_name="unpack_soc",
            top_node=root.top,
            nodes=nodes,
        )

        # Per-register TypedDict body must be emitted at module scope.
        assert "_control_Fields(TypedDict" in rendered
        # The Unpack-based write_fields signature must reference it.
        assert "def write_fields(self, **fields: Unpack[" in rendered

    def test_multidim_array_stub_has_tuple_overload(self) -> None:
        """Multi-dim array outermost class emits a tight tuple overload.

        Renders the stub for ``reg foo[2][4];`` and asserts that the
        outermost-array ``__getitem__`` overload set includes a
        per-axis ``tuple[Annotated[int, Range(0, A-1)], ...]`` form.
        """
        from jinja2 import Environment, PackageLoader, select_autoescape

        rdl_src = """
        addrmap matrix_soc {
            reg {
                field { sw = rw; hw = r; } val[31:0];
            } foo[2][4] @ 0x0000;
        };
        """

        rdl = RDLCompiler()
        rdl.compile_file(self._write_rdl(rdl_src))
        root = rdl.elaborate()

        exporter = Pybind11Exporter()
        nodes = exporter._collect_nodes(root.top)

        env = Environment(
            loader=PackageLoader("peakrdl_pybind11", "templates"),
            autoescape=select_autoescape(),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        env.filters["pybind_name"] = exporter._pybind_name_from_node
        env.filters["register_type"] = exporter._register_type_name
        env.filters["safe_id"] = exporter._sanitize_identifier
        env.filters["named_type"] = exporter._named_type_for_node
        env.filters["members"] = exporter._members_for_node
        env.filters["field_encode_members"] = exporter._field_encode_members_for_node
        template = env.get_template("stubs.pyi.jinja")
        rendered = template.render(
            soc_name="matrix_soc",
            top_node=root.top,
            nodes=nodes,
        )

        # Per-axis tight tuple overload: 2 axes -> Range(0, 1) and Range(0, 3).
        assert "tuple[Annotated[int, Range(0, 1)], Annotated[int, Range(0, 3)]]" in rendered

    def test_schema_preserves_register_and_field_udps(self, tmp_path: Path) -> None:
        source = tmp_path / "udps.rdl"
        source.write_text("""
            property chip_tag { type=string; component=reg; };
            property safe_read { type=boolean; component=field; };
            addrmap udp_soc {
                reg {
                    chip_tag="control";
                    field {sw=rw; hw=r; safe_read=true;} value[31:0];
                } ctrl;
            };
        """)
        compiler = RDLCompiler()
        compiler.compile_file(str(source))
        output = tmp_path / "generated"
        Pybind11Exporter().export(compiler.elaborate().top, output, soc_name="udp_soc")
        schema = json.loads((output / "schema.json").read_text())
        register = schema["soc"]["children"][0]
        assert register["udps"] == {"chip_tag": "control"}
        assert register["fields"][0]["udps"] == {"safe_read": True}

    @staticmethod
    def _write_rdl(content):
        """Write RDL content to a temporary file"""
        fd, path = tempfile.mkstemp(suffix='.rdl')
        os.write(fd, content.encode('utf-8'))
        os.close(fd)
        return path


class TestMasters:
    """Test Master implementations"""
    
    def test_mock_master(self):
        """Test MockMaster basic functionality"""
        from peakrdl_pybind11.masters import MockMaster
        
        master = MockMaster()
        
        # Test write and read
        master.write(0x1000, 0x12345678, 4)
        value = master.read(0x1000, 4)
        assert value == 0x12345678
        
        # Test reading unwritten address returns 0
        value = master.read(0x2000, 4)
        assert value == 0
        
        # Test reset
        master.reset()
        value = master.read(0x1000, 4)
        assert value == 0
    
    def test_callback_master(self):
        """Test CallbackMaster functionality"""
        from peakrdl_pybind11.masters import CallbackMaster
        
        read_calls = []
        write_calls = []
        
        def read_cb(addr, width):
            read_calls.append((addr, width))
            return 0x42
        
        def write_cb(addr, value, width):
            write_calls.append((addr, value, width))
        
        master = CallbackMaster(read_callback=read_cb, write_callback=write_cb)
        
        # Test read
        value = master.read(0x1000, 4)
        assert value == 0x42
        assert len(read_calls) == 1
        assert read_calls[0] == (0x1000, 4)
        
        # Test write
        master.write(0x2000, 0x99, 2)
        assert len(write_calls) == 1
        assert write_calls[0] == (0x2000, 0x99, 2)
