#!/usr/bin/env python3
"""Warm per-access latency on the same flat 1024-register map, both backends.

Run with the interpreter used to build the optional package extension:
    python benchmarks/bench_native_masters.py --number 10000 --repeat 5

The generated module is built once with CMake. Setup/attachment, Python Event
materialization and JSON persistence are excluded from access timing. Cache
rows time read hits before measuring writes (which invalidate the window).
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import timeit
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))


def build_chip(root: object, work: Path) -> object:
    import pybind11

    from peakrdl_pybind11 import Pybind11Exporter

    out = work / "chip"
    Pybind11Exporter().export(root, str(out), soc_name="middleware_bench", output_profile="minimal")
    build = work / "build"
    env = {**os.environ, "pybind11_DIR": pybind11.get_cmake_dir()}
    for command in (
        [
            "cmake",
            "-S",
            str(out),
            "-B",
            str(build),
            f"-DPython_EXECUTABLE={sys.executable}",
            "-DCMAKE_BUILD_TYPE=Release",
        ],
        ["cmake", "--build", str(build), "--config", "Release", "-j", "2"],
    ):
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
    extension = next(iter(list(build.rglob("*.so")) + list(build.rglob("*.pyd"))))
    shutil.copy(extension, out / "middleware_bench")
    sys.path.insert(0, str(out))
    return importlib.import_module("middleware_bench")


def cases(soc: object) -> list[tuple[str, object, object | None]]:
    from peakrdl_pybind11.masters import (
        MockMaster,
        NativeCachingLayer,
        NativeMockMaster,
        NativeObserverChain,
        NativeRecordingMaster,
        NativeSimMaster,
        RecordingMaster,
        SimMaster,
    )
    from peakrdl_pybind11.masters._middleware import PythonCachingLayer, PythonObserverChain

    py_cache = PythonCachingLayer(MockMaster())
    native_cache = NativeCachingLayer(NativeMockMaster())
    py_observers = PythonObserverChain(MockMaster())
    native_observers = NativeObserverChain(NativeMockMaster())
    py_callback = PythonObserverChain(MockMaster())
    native_callback = NativeObserverChain(NativeMockMaster())
    py_callback.add_read(lambda event: None)
    native_callback.add_read(lambda event: None)
    py_stack_cache = PythonCachingLayer(SimMaster(soc=soc))
    native_stack_cache = NativeCachingLayer(NativeSimMaster())
    return [
        ("Python MockMaster", MockMaster(), None),
        ("Native MockMaster", NativeMockMaster(), None),
        ("Python RecordingMaster", RecordingMaster(MockMaster()), None),
        ("Native RecordingMaster", NativeRecordingMaster(NativeMockMaster()), None),
        ("Python SimMaster", SimMaster(soc=soc), None),
        ("Native SimMaster", NativeSimMaster(), None),
        ("Python cache hit", py_cache, py_cache),
        ("Native cache hit", native_cache, native_cache),
        ("Python observers (idle)", py_observers, None),
        ("Native observers (idle)", native_observers, None),
        ("Python observers (1 read hook)", py_callback, None),
        ("Native observers (1 read hook)", native_callback, None),
        ("Python full stack", RecordingMaster(PythonObserverChain(py_stack_cache)), py_stack_cache),
        (
            "Native full stack",
            NativeRecordingMaster(NativeObserverChain(native_stack_cache)),
            native_stack_cache,
        ),
    ]


def measure(soc: object, chip: object | None, number: int, repeat: int) -> dict:
    results = {}
    register = soc.r1023
    address = int(register.offset if chip else register.address)
    for name, master, cache in cases(soc):
        # Original RecordingMaster has no attach_soc; find the first middleware
        # that propagates attachment through its remaining inner chain.
        current = master
        while current is not None and not hasattr(current, "attach_soc"):
            current = getattr(current, "inner", None)
        if current is not None:
            current.attach_soc(soc)
        soc.attach_master(chip.wrap_master(master) if chip else master)
        register.write(0x1234)
        if cache is not None:
            cache.cache_for(address, 3600)
        read_timer = timeit.Timer(lambda: register.read(raw=True))
        write_timer = timeit.Timer(lambda: register.write(0x1234))
        read_us = statistics.median(read_timer.repeat(repeat, number)) * 1e6 / number
        write_us = statistics.median(write_timer.repeat(repeat, number)) * 1e6 / number
        results[name] = {"read_us": read_us, "write_us": write_us}
    return results


def run(number: int, repeat: int) -> dict:
    from systemrdl import RDLCompiler

    from peakrdl_pybind11.datadriven import build_database, create
    from peakrdl_pybind11.masters import NativeMockMaster, NativeRecordingMaster, native_available

    if not native_available():
        raise RuntimeError("Build the optional extension first: python setup.py build_ext --inplace")
    with tempfile.TemporaryDirectory(prefix="native_middleware_", ignore_cleanup_errors=True) as directory:
        work = Path(directory)
        rdl = work / "bench.rdl"
        rdl.write_text(
            "reg r_t { field { sw=rw; hw=r; onwrite=woset; } flags[7:0]; "
            "field { sw=rw; hw=r; } data[31:8]; }; addrmap top {\n"
            + "\n".join(f"r_t r{i} @ {i * 4};" for i in range(1024))
            + "\n};\n"
        )
        compiler = RDLCompiler()
        compiler.compile_file(str(rdl))
        root = compiler.elaborate()
        chip = build_chip(root.top, work)
        results = {
            "native_chip": measure(chip.create(), chip, number, repeat),
            "data": measure(create(build_database(root)), None, number, repeat),
        }
        record = NativeRecordingMaster(NativeMockMaster())
        for i in range(10000):
            record.write(i * 4, i, 4)
        results["event_materialization_us"] = (
            statistics.median(timeit.repeat(lambda: record.events, number=1, repeat=repeat)) * 1e6 / 10000
        )
        return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--number", type=int, default=10000)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    results = run(args.number, args.repeat)
    print("| Master | Native chip read / write (us) | Data read / write (us) |")
    print("|---|---:|---:|")
    for name, native in results["native_chip"].items():
        data = results["data"][name]
        print(
            f"| {name} | {native['read_us']:.3f} / {native['write_us']:.3f} | "
            f"{data['read_us']:.3f} / {data['write_us']:.3f} |"
        )
    print(f"Event materialization: {results['event_materialization_us']:.3f} us/event")
    if args.json:
        args.json.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    main()
