"""Optional SystemRDL annotations understood by the derived signoff suites."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from systemrdl import RDLCompiler


def register_udps(compiler: RDLCompiler) -> None:
    """Register string-valued domains and a reason-valued ``signoff_skip``.

    Like ``Pybind11Exporter.register_udps``, these are hard registrations:
    programmatic callers do not also need property declarations in the RDL.
    Alternatively, declare equivalent string UDPs directly in the source.
    """
    from systemrdl import component
    from systemrdl.udp import UDPDefinition

    scopes = {component.Addrmap, component.Regfile, component.Reg, component.Field, component.Mem}
    for name in ("power_domain", "security_domain", "signoff_skip"):
        definition = type(
            f"_Signoff_{name}",
            (UDPDefinition,),
            {"name": name, "valid_components": scopes, "valid_type": str},
        )
        compiler.register_udp(definition, soft=False)
