"""The shipped ``pybind11_udps.rdl`` must declare exactly the exporter's UDPs.

``peakrdl pybind11`` registers its UDPs soft, so RDL using ``is_flag`` etc.
only compiles when these declarations are passed first.
"""

from __future__ import annotations

import pytest
from systemrdl import RDLCompiler
from systemrdl.messages import RDLCompileError

from peakrdl_pybind11 import UDP_RDL_PATH
from peakrdl_pybind11.__peakrdl__ import Exporter
from peakrdl_pybind11.exporter import _KNOWN_UDPS

_USER_RDL = """
addrmap top {
    reg {
        is_flag = true;
        field { sw = rw; hw = r; flag_names = "a,b"; flag_disable = "1"; } f[2] = 0;
    } r0;
};
"""


def _compile_cli_style(tmp_path, *, with_udp_rdl: bool):
    """Mirror peakrdl-cli: plugin ``udp_definitions`` registered soft."""
    user = tmp_path / "user.rdl"
    user.write_text(_USER_RDL)
    rdlc = RDLCompiler()
    for udp in Exporter.udp_definitions:
        rdlc.register_udp(udp)
    if with_udp_rdl:
        rdlc.compile_file(str(UDP_RDL_PATH))
    rdlc.compile_file(str(user))
    return rdlc.elaborate().top


def test_cli_style_compile_needs_the_shipped_declarations(tmp_path) -> None:
    with pytest.raises(RDLCompileError):
        _compile_cli_style(tmp_path, with_udp_rdl=False)

    top = _compile_cli_style(tmp_path, with_udp_rdl=True)
    reg = top.get_child_by_name("r0")
    assert reg.get_property("is_flag") is True
    field = reg.get_child_by_name("f")
    assert field.get_property("flag_names") == "a,b"
    assert field.get_property("flag_disable") == "1"


def test_declarations_match_known_udps() -> None:
    """Declared name/scope/type per UDP equals ``_KNOWN_UDPS`` (soft check is strict)."""
    import re

    declared = {
        m.group(1): (m.group(3), m.group(2))
        for m in re.finditer(
            r"property\s+(\w+)\s*\{\s*type\s*=\s*(\w+);\s*component\s*=\s*(\w+);\s*\}",
            UDP_RDL_PATH.read_text(),
        )
    }
    py_to_rdl = {bool: "boolean", str: "string"}
    expected = {name: (comp, py_to_rdl[typ]) for name, comp, typ in _KNOWN_UDPS}
    assert declared == expected
