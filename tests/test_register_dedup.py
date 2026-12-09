"""Shared native register types must preserve each instance's behaviour."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11 import Pybind11Exporter


BASE_FIELD = "field { sw=rw; hw=r; } data[7:0];"


def _export(tmp_path: Path, rdl_text: str, **options):
    source = tmp_path / "top.rdl"
    source.write_text(rdl_text)
    compiler = RDLCompiler()
    Pybind11Exporter.register_udps(compiler)
    compiler.compile_file(str(source))
    root = compiler.elaborate()
    output = tmp_path / "out"
    Pybind11Exporter().export(root.top, str(output), **options)
    return output


@pytest.mark.parametrize(
    "options", [{"split_bindings": 0}, {"split_bindings": 1}, {"split_by_hierarchy": True}]
)
def test_reused_and_separate_definitions_share_native_types(tmp_path, options):
    output = _export(
        tmp_path,
        f"""
        reg first_t {{ {BASE_FIELD} }};
        reg separate_t {{ {BASE_FIELD} }};
        regfile block_t {{ first_t one @ 0x0; separate_t two @ 0x10; }};
        addrmap sharing_soc {{
            block_t left @ 0x100;
            block_t right @ 0x200;
            separate_t scalar @ 0x300;
            separate_t table[2] @ 0x400;
        }};
        """,
        **options,
    )
    header = (output / "sharing_soc_descriptors.hpp").read_text()
    assert len(re.findall(r"class \w+ : public RegisterBase \{", header)) == 1
    assert len(re.findall(r"class \w+ : public FieldBase \{", header)) == 1
    bindings = "".join(path.read_text() for path in output.glob("sharing_soc_bindings*.cpp"))
    assert len(re.findall(r"py::class_<\w+_t, RegisterBase>", bindings)) == 1
    # Concrete attributes and array return types must reference existing types,
    # not removed per-path declarations. Named-definition protocols stay separate.
    tree = ast.parse((output / "__init__.pyi").read_text())
    classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    concrete = {name for name in classes if name.endswith("_t") and "__" in name and "array" not in name}
    # Structurally identical regfiles (left/right) share one class as well.
    assert concrete == {"sharing_soc__left__one_t", "sharing_soc__left_t"}
    assert "FirstT" in classes and "SeparateT" in classes
    returns = {
        ast.unparse(node.returns)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "__getitem__" and node.returns
    }
    assert "sharing_soc__left__one_t" in returns


@pytest.mark.parametrize(
    "register_body",
    [
        "regwidth=64; " + BASE_FIELD,
        'desc="register documentation"; ' + BASE_FIELD,
        "field { sw=rw; hw=r; } other[7:0];",
        "field { sw=rw; hw=r; } data[15:8];",
        "field { sw=rw; hw=r; } data[3:0];",
        "field { sw=r; hw=w; } data[7:0];",
        'field { sw=rw; hw=r; desc="field documentation"; } data[7:0];',
        "field { sw=rw; hw=r; onread=rclr; } data[7:0];",
        "field { sw=rw; hw=r; onwrite=woclr; } data[7:0];",
        "field { sw=rw; hw=r; singlepulse; } data[0:0] = 0;",
        "field { sw=rw; hw=r; encode=mode_e; } data[7:0];",
        "is_flag=true; " + BASE_FIELD,
        "is_enum=true; " + BASE_FIELD,
    ],
)
def test_output_affecting_properties_keep_types_distinct(tmp_path, register_body):
    output = _export(
        tmp_path,
        f"""
        enum mode_e {{ OFF=0; ON=1; }};
        reg plain_t {{ {BASE_FIELD} }};
        reg changed_t {{ {register_body} }};
        addrmap distinct_soc {{ plain_t first; changed_t second; }};
        """,
    )
    header = (output / "distinct_soc_descriptors.hpp").read_text()
    assert len(re.findall(r"class \w+ : public RegisterBase \{", header)) == 2


INTEGRATION_RDL = """
enum mode_e { OFF=0; ON=1; };
enum other_mode_e { OFF=0; ON=2; };
reg common_t { field { sw=rw; hw=r; } data[7:0]; };
reg separate_t { field { sw=rw; hw=r; } data[7:0]; };
reg encoded_t { field { sw=rw; hw=r; encode=mode_e; } data[7:0]; };
reg other_encoded_t { field { sw=rw; hw=r; encode=other_mode_e; } data[7:0]; };
reg flagged_t { is_flag=true; field { sw=rw; hw=r; } enabled[0:0]; };
reg renamed_flag_t { is_flag=true; field { sw=rw; hw=r; flag_names="GO"; } enabled[0:0]; };
reg plain_bit_t { field { sw=rw; hw=r; } bit_value[0:0] = 0; };
reg pulse_t { field { sw=rw; hw=r; singlepulse; } bit_value[0:0] = 0; };
reg side_effect_t { field { sw=rw; hw=r; onread=rclr; } data[7:0]; };
reg documented_t { desc="Different register"; field { sw=rw; hw=r; } data[7:0]; };
regfile block_t { common_t one @ 0x10; separate_t two @ 0x20; };
addrmap register_dedup_soc {
    common_t zero @ 0x0;
    block_t left @ 0x100;
    block_t right @ 0x200;
    common_t scalar @ 0x300;
    separate_t words[2] @ 0x400;
    separate_t matrix[2][2] @ 0x500;
    external mem { mementries=2; memwidth=32; common_t entry; } memory @ 0x600;
    encoded_t encoded_a @ 0x700;
    encoded_t encoded_b @ 0x710;
    other_encoded_t encoded_other @ 0x720;
    flagged_t flag_a @ 0x730;
    flagged_t flag_b @ 0x740;
    renamed_flag_t renamed_flag @ 0x744;
    side_effect_t destructive @ 0x750;
    documented_t documented @ 0x760;
    plain_bit_t plain_bit @ 0x770;
    pulse_t pulse @ 0x780;
};
"""


@pytest.fixture(scope="module")
def dedup_module(tmp_path_factory):
    if shutil.which("cmake") is None:
        pytest.skip("cmake unavailable")
    pybind11 = pytest.importorskip("pybind11")
    output = _export(tmp_path_factory.mktemp("register_dedup"), INTEGRATION_RDL, split_by_hierarchy=True)
    build = output / "build"
    env = {**os.environ, "pybind11_DIR": pybind11.get_cmake_dir()}
    subprocess.run(
        ["cmake", "-S", str(output), "-B", str(build), f"-DPython_EXECUTABLE={sys.executable}"],
        env=env,
        check=True,
    )
    subprocess.run(
        ["cmake", "--build", str(build), "--config", "Release", "-j2"], env=env, check=True
    )
    package = output / "register_dedup_soc"
    extension = next(
        path
        for path in build.rglob("_register_dedup_soc_native*")
        if path.is_file() and path.suffix in (".so", ".pyd")
    )
    shutil.copy(extension, package)
    spec = importlib.util.spec_from_file_location("register_dedup_soc", package / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, output


@pytest.mark.integration
def test_shared_instances_keep_names_addresses_paths_and_storage(dedup_module):
    module, output = dedup_module
    soc = module.create()
    soc.attach_master(module.MockMaster())
    instances = [
        (soc.zero, "zero", 0x0, "register_dedup_soc.zero"),
        (soc.left.one, "one", 0x110, "register_dedup_soc.left.one"),
        (soc.left.two, "two", 0x120, "register_dedup_soc.left.two"),
        (soc.right.one, "one", 0x210, "register_dedup_soc.right.one"),
        (soc.right.two, "two", 0x220, "register_dedup_soc.right.two"),
        (soc.scalar, "scalar", 0x300, "register_dedup_soc.scalar"),
        (soc.words[1], "words", 0x404, "register_dedup_soc.words[]"),
        (soc.matrix[1, 1], "matrix", 0x50C, "register_dedup_soc.matrix[][]"),
        (soc.memory.entry, "entry", 0x600, "register_dedup_soc.memory.entry"),
    ]
    shared_type = type(soc.left.one)
    for value, (reg, name, address, path) in enumerate(instances, 1):
        assert type(reg) is shared_type
        assert (reg.name, reg.offset) == (name, address)
        assert (reg.info.name, reg.info.address, reg.info.path) == (name, address, path)
        assert reg.data.info.path == f"{path}.data"
        assert reg.info.fields["data"].path == f"{path}.data"
        assert f"'{name}'" in repr(reg)
        reg.data.write(value)
    for value, (reg, *_) in enumerate(instances, 1):
        assert int(reg.data.read()) == value
    # The path-specific schema remains complete even when native classes share.
    schema_text = (output / "schema.json").read_text()
    json.loads(schema_text)
    assert "left.one" in schema_text and "right.two" in schema_text


@pytest.mark.integration
def test_shared_enums_and_side_effects_are_not_cross_contaminated(dedup_module):
    module, _ = dedup_module
    soc = module.create()
    soc.attach_master(module.MockMaster())
    assert type(soc.encoded_a) is type(soc.encoded_b)
    assert type(soc.encoded_a) is not type(soc.encoded_other)
    assert [int(choice) for choice in soc.encoded_b.data.choices] == [0, 1]
    assert [int(choice) for choice in soc.encoded_other.data.choices] == [0, 2]
    soc.encoded_b.data.write(soc.encoded_b.data.choices[1])
    assert soc.encoded_b.data.read().decoded() is soc.encoded_b.data.choices[1]
    assert type(soc.flag_a) is type(soc.flag_b)
    soc.flag_b.enabled.write(1)
    assert soc.flag_b.read().enabled == 1
    assert type(soc.flag_b) is not type(soc.renamed_flag)
    soc.renamed_flag.enabled.write(1)
    assert soc.renamed_flag.read().GO == 1
    assert type(soc.plain_bit) is not type(soc.pulse)
    assert soc.plain_bit.bit_value.info.singlepulse is False
    assert soc.pulse.bit_value.info.singlepulse is True
    assert type(soc.scalar) is not type(soc.destructive)
    assert soc.scalar.data.info.on_read is None
    assert soc.destructive.data.info.on_read == "rclr"
    assert soc.destructive.info.fields["data"].on_read == "rclr"
    assert soc.destructive.data.info.path == "register_dedup_soc.destructive.data"
    assert type(soc.scalar) is not type(soc.documented)
    assert soc.documented.info.desc == "Different register"
