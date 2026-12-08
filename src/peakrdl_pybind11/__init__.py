"""
PeakRDL-pybind11
Export SystemRDL to PyBind11 modules for Python-based hardware testing
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .exporter import Pybind11Exporter
    from .int_types import FieldInt, RegisterInt, RegisterIntEnum, RegisterIntFlag
    from .output_config import OutputConfig
    from .runtime.transactions import Burst, Read, Write
    from .runtime.values import FieldValue, RegisterValue

try:
    __version__ = version("peakrdl-pybind11")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"


# SystemRDL declarations of the exporter's UDPs, for ``peakrdl pybind11``
# (the CLI registers them soft, so the RDL must declare them).
UDP_RDL_PATH = Path(__file__).with_name("pybind11_udps.rdl")

__all__ = [
    "UDP_RDL_PATH",
    "Burst",
    "FieldInt",
    "FieldValue",
    "OutputConfig",
    "Pybind11Exporter",
    "Read",
    "RegisterInt",
    "RegisterIntEnum",
    "RegisterIntFlag",
    "RegisterValue",
    "Write",
]


def __getattr__(name: str) -> type:
    if name == "Pybind11Exporter":
        from .exporter import Pybind11Exporter

        return Pybind11Exporter
    if name == "OutputConfig":
        from .output_config import OutputConfig

        return OutputConfig
    if name == "RegisterInt":
        from .int_types import RegisterInt

        return RegisterInt
    if name == "RegisterIntFlag":
        from .int_types import RegisterIntFlag

        return RegisterIntFlag
    if name == "RegisterIntEnum":
        from .int_types import RegisterIntEnum

        return RegisterIntEnum
    if name == "FieldInt":
        from .int_types import FieldInt

        return FieldInt
    if name in ("RegisterValue", "FieldValue"):
        from .runtime.values import FieldValue, RegisterValue

        return {"RegisterValue": RegisterValue, "FieldValue": FieldValue}[name]
    if name in ("Read", "Write", "Burst"):
        from .runtime.transactions import Burst, Read, Write

        return {"Read": Read, "Write": Write, "Burst": Burst}[name]
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
