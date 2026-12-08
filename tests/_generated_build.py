"""Export, compile and import a generated SoC module for integration tests.

Every test that needs a real generated extension goes through
:func:`build_generated_module`. It points CMake at the running interpreter
(``-DPython_EXECUTABLE``) and at the pybind11 install that interpreter sees
(``pybind11_DIR``), so the extension's ABI tag always matches the test run.

Only a missing toolchain (no ``cmake`` on PATH, ``pybind11`` not importable)
skips. A configure, compile or import failure fails the test with the tail of
the compiler output: a broken build must never pass as a skip.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from systemrdl import RDLCompiler
from systemrdl.node import Node

from peakrdl_pybind11 import Pybind11Exporter

_OUTPUT_TAIL = 4000
_cache: dict[tuple[Any, ...], ModuleType] = {}


def build_generated_module(
    workdir: Path,
    source: str | Node,
    soc_name: str,
    *,
    exporter: Pybind11Exporter | None = None,
    cmake_args: Sequence[str] = (),
    **export_kwargs: Any,
) -> ModuleType:
    """Return the imported generated package ``soc_name`` built from ``source``.

    ``source`` is SystemRDL text or an elaborated node. Builds from RDL text
    with a default exporter are memoized per process, so files sharing a map
    share one compile.
    """
    if shutil.which("cmake") is None:
        pytest.skip("cmake is unavailable")
    pybind11 = pytest.importorskip("pybind11")

    key = None
    if isinstance(source, str) and exporter is None:
        key = (source, soc_name, tuple(cmake_args), tuple(sorted(export_kwargs.items())))
        if key in _cache:
            return _cache[key]

    workdir = Path(workdir)
    if isinstance(source, str):
        rdl_path = workdir / f"{soc_name}.rdl"
        rdl_path.write_text(source)
        compiler = RDLCompiler()
        Pybind11Exporter.register_udps(compiler)
        compiler.compile_file(str(rdl_path))
        source = compiler.elaborate().top

    output = workdir / f"{soc_name}_out"
    (exporter or Pybind11Exporter()).export(source, str(output), soc_name=soc_name, **export_kwargs)
    build = output / "build"
    env = {**os.environ, "pybind11_DIR": pybind11.get_cmake_dir()}
    for command in (
        [
            "cmake",
            "-S",
            str(output),
            "-B",
            str(build),
            f"-DPython_EXECUTABLE={sys.executable}",
            "-DCMAKE_BUILD_TYPE=Release",
            *cmake_args,
        ],
        ["cmake", "--build", str(build), "--config", "Release", "--parallel", str(os.cpu_count() or 2)],
    ):
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=1200)
        if result.returncode:
            log = (result.stdout + result.stderr)[-_OUTPUT_TAIL:]
            pytest.fail(f"{' '.join(command)} exited {result.returncode}:\n{log}", pytrace=False)

    extensions = [
        path
        for path in build.rglob(f"_{soc_name}_native*")
        if path.is_file() and path.suffix in (".so", ".pyd")
    ]
    if not extensions:
        pytest.fail(f"cmake produced no _{soc_name}_native extension under {build}", pytrace=False)
    shutil.copy2(extensions[0], output / soc_name / extensions[0].name)

    # A previous build of the same package name must not shadow this one.
    for name in [name for name in sys.modules if name == soc_name or name.startswith(f"{soc_name}.")]:
        del sys.modules[name]
    sys.path.insert(0, str(output))
    try:
        module = importlib.import_module(soc_name)
    finally:
        sys.path.remove(str(output))
    if key is not None:
        _cache[key] = module
    return module
