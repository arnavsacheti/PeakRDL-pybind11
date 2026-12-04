"""Optional, prebuilt middleware; chip exports never compile these sources."""

import os

from pybind11.setup_helpers import Pybind11Extension, build_ext
from setuptools import setup

setup(
    ext_modules=(
        []
        if os.environ.get("PEAKRDL_PYBIND11_NO_NATIVE") == "1"
        else [
            Pybind11Extension(
                "peakrdl_pybind11._native",
                ["src/peakrdl_pybind11/_native/module.cpp"],
                cxx_std=11,
                optional=True,
            )
        ]
    ),
    cmdclass={"build_ext": build_ext},
)
