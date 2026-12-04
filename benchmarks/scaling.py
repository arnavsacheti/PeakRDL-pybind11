#!/usr/bin/env python3
"""Scaling benchmark: export / build / import / runtime cost vs register count.

Shapes (all registers have 4 fields, 64 registers per regfile):

* ``flat``       - N/64 separately instantiated regfiles (parent classes and
                   per-path metadata still grow; register classes are shared).
* ``arrayed``    - one ``rf_t blk[N/64]`` array.
* ``replicated`` - 16 distinct regfile types, each arrayed (fixed type
                   count, growing instance count).
* ``memrich``    - arrayed register blocks plus six external memory windows,
                   including a two-dimensional array of memories. Memory depth
                   grows to 1M words; native measurement is export-only.

Per (shape, N) it records export time/size/RSS, optionally the CMake build
(wall, CPU, peak compiler RSS, .so size), and, from a fresh warm child
process, import time, ``create()`` time, steady RSS and native-master
access latency.  A pure-Python dict-backed "data-driven" baseline (the
shape of PeakRDL-PyRAL) is measured on the same register map.

Gates are same-run ratios, not host-dependent absolutes::

    python benchmarks/scaling.py --sizes 1024 16384 --out result.json
    python benchmarks/scaling.py --sizes 1024 16384 --build --check baseline.json
    python benchmarks/scaling.py --backend data --sizes 1024 16384 100000 1048576 --out data.json

``--check`` fails (exit 1) when, within this run, access latency at the
largest N exceeds ``--latency-ratio`` x the smallest N, when metrics that
must not grow with instance count (register-type codegen for every shape,
arrayed/replicated generated and .so size) grow more than ``--flat-ratio``,
or when any time metric regresses more than ``--regress-ratio`` against the baseline.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

REGS_PER_BLOCK = 64
N_TYPES = 16
SHAPES = ("flat", "arrayed", "replicated", "memrich")

# Metrics that must stay ~flat as N grows for these shapes.
FLAT_METRICS = {
    "flat": ("register_type_codegen_bytes",),
    "arrayed": ("so_bytes", "gen_bytes", "register_type_codegen_bytes"),
    "replicated": ("so_bytes", "gen_bytes", "register_type_codegen_bytes"),
}
FLAT_METRICS["memrich"] = ("register_type_codegen_bytes", "gen_bytes")
# Time metrics compared against a baseline file.
REGRESS_METRICS = (
    "export_s",
    "import_s",
    "create_s",
    "build_wall_s",
    "read_us",
    "write_us",
    "mem_read_us",
    "mem_write_us",
    "mem_array_read_us",
    "mem_array_write_us",
    "mem_slice_4096_s",
)

REG_T = (
    "reg r_t { regwidth = 32;"
    " field { sw=rw; hw=r; } a[7:0] = 0; field { sw=rw; hw=r; } b[15:8] = 0;"
    " field { sw=r; hw=w; } c[23:16]; field { sw=rw; hw=r; } d[31:24] = 0; };\n"
)


def _regfile(name: str, count: int = REGS_PER_BLOCK) -> str:
    body = "\n".join(f"  r_t r{i} @ {i * 4:#x};" for i in range(count))
    return f"regfile {name} {{\n{body}\n}};\n"


def make_rdl(shape: str, n: int, *, backend: str = "data") -> tuple[str, str]:
    """Return exactly N registers, plus a probe-register expression under ``s``.

    The probe is the last register of the shape's own (flat/arrayed) path when any full
    block exists, else the tail register (only for n < 64).
    """
    if shape == "memrich":
        if n < 7:
            raise ValueError("memrich requires at least seven registers")
        # Each native memory requires an explicit register entry declaration.
        # Six such declarations are included in the exact N-register population.
        registers, expr = make_rdl("arrayed", n - 6)
        definitions, body = registers.split("addrmap top {", 1)
        body = body.rsplit("};", 1)[0]
        depth, bank_depth = max(4096, n), max(1024, n // 4)
        base = 1 << 32
        rom = base + depth * 4 + 0x1000
        banks = rom + 0x2000
        memory = """
mem memory_t #(longint DEPTH=4096) {
    mementries=DEPTH; memwidth=32; sw=rw; r_t entry;
};
"""
        instances = (
            f"external memory_t #(.DEPTH({depth})) ram @ {base:#x};\n"
            f"external memory_t #(.DEPTH(1024)) rom @ {rom:#x}; rom->sw=r;\n"
        )
        if backend == "native":
            # Native descriptors/memories.hpp.jinja:10 raises ValueError when an
            # array index is unknown. Keep the same six windows and physical
            # layout as separate declarations for native export-only metrics.
            # A strict xfail regression test makes the unsupported array visible.
            instances += "".join(
                f"external memory_t #(.DEPTH({bank_depth})) bank{i} @ {banks + i * bank_depth * 4:#x};\n"
                for i in range(4)
            )
        else:
            instances += f"external memory_t #(.DEPTH({bank_depth})) banks[2][2] @ {banks:#x} += {bank_depth * 4:#x};\n"
        return definitions + memory + "addrmap top {" + body + instances + "};\n", expr
    if n < 1:
        raise ValueError("n must be positive")
    blocks, tail = divmod(n, REGS_PER_BLOCK)
    stride = REGS_PER_BLOCK * 4
    defs = REG_T
    instances: list[str] = []
    expr: str | None = None
    if shape == "flat":
        defs += _regfile("rf_t")
        instances = [f"  rf_t blk{j} @ {j * stride:#x};" for j in range(blocks)]
        if blocks:
            expr = f"s.blk{blocks - 1}.r{REGS_PER_BLOCK - 1}"
    elif shape == "arrayed":
        defs += _regfile("rf_t")
        if blocks:
            instances = [f"  rf_t blk[{blocks}] @ 0x0 += {stride:#x};"]
            expr = f"s.blk[{blocks - 1}].r{REGS_PER_BLOCK - 1}"
    elif shape == "replicated":
        defs += "".join(_regfile(f"rf{t}_t") for t in range(N_TYPES))
        per, remainder = divmod(blocks, N_TYPES)
        offset = 0
        for t in range(N_TYPES):
            count = per + (t < remainder)
            if count:
                instances.append(f"  rf{t}_t t{t}[{count}] @ {offset:#x} += {stride:#x};")
                expr = f"s.t{t}[{count - 1}].r{REGS_PER_BLOCK - 1}"
                offset += count * stride
    else:
        raise ValueError(shape)
    if tail:
        defs += _regfile("tail_t", tail)
        instances.append(f"  tail_t tail @ {blocks * stride:#x};")
        # Keep ``expr`` on the shape's own (arrayed / flat) path when one exists: probing the
        # tail would compare different navigation depths across sizes and void the latency gate.
        if expr is None:
            expr = f"s.tail.r{tail - 1}"
    return defs + "addrmap top {\n" + "\n".join(instances) + "\n};\n", expr


_BUILD_HELPER = """
import json, resource, subprocess, sys, time
t = time.perf_counter()
p = subprocess.run(sys.argv[1:], capture_output=True, text=True)
wall = time.perf_counter() - t
r = resource.getrusage(resource.RUSAGE_CHILDREN)
print(json.dumps({"rc": p.returncode, "err": p.stderr[-500:], "wall": wall,
                  "cpu": r.ru_utime + r.ru_stime, "maxrss": r.ru_maxrss}))
"""

_EXPORT_CHILD = """
import json, resource, sys, time
sys.path.insert(0, sys.argv[3])
from systemrdl import RDLCompiler
if sys.argv[4] == "data":
    from peakrdl_pybind11.datadriven import build_database
else:
    from peakrdl_pybind11 import Pybind11Exporter
start = time.perf_counter()
c = RDLCompiler(); c.compile_file(sys.argv[1]); root = c.elaborate()
compile_s = time.perf_counter() - start
compile_peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
t = time.perf_counter()
if sys.argv[4] == "data":
    db = build_database(root); db.save(sys.argv[2])
    extra = {"register_count": db.register_count, "type_count": len(db.types), "table_bytes": db.table_bytes}
else:
    Pybind11Exporter().export(root.top, sys.argv[2], soc_name="soc", split_by_hierarchy=True)
    extra = {}
print(json.dumps({"export_s": time.perf_counter() - t, "compile_s": compile_s,
                  "maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  "export_extra_maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - compile_peak_rss,
                  **extra}))
"""


def _to_bytes(maxrss: int) -> int:
    return maxrss if sys.platform == "darwin" else maxrss * 1024


def _du(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _section_bytes(data: bytes, name: str) -> int:
    """Measure an explicitly delimited generated source region."""
    _, begin, body = data.partition(f"// BEGIN {name}\n".encode())
    body, end, _ = body.partition(f"// END {name}".encode())
    if not begin or not end:
        raise ValueError(f"missing generated source boundary: {name}")
    return len(body)


def _source_sizes(gen: Path) -> dict[str, int]:
    """Separate shared native types from still-instance-specific output.

    Count both root/package copies of runtime, stub and schema files because
    gen_bytes measures all files actually emitted. Chunk files contain only
    register/field bindings; the main binding owns the parent containers.
    """
    descriptor = (gen / "soc_descriptors.hpp").read_bytes()
    binding = (gen / "soc_bindings.cpp").read_bytes()
    register_bytes = _section_bytes(descriptor, "REGISTER TYPES") + sum(
        path.stat().st_size for path in gen.glob("soc_bindings_*.cpp")
    )
    parent_bytes = (
        _section_bytes(descriptor, "FORWARD DECLARATIONS")
        + _section_bytes(descriptor, "INSTANCE CONTAINERS")
        + _section_bytes(binding, "INSTANCE BINDINGS")
    )
    runtime_bytes = sum(path.stat().st_size for path in gen.rglob("__init__.py"))
    stub_bytes = sum(path.stat().st_size for path in gen.rglob("*.pyi"))
    schema_bytes = sum(path.stat().st_size for path in gen.rglob("schema.json"))
    return {
        "register_type_count": descriptor.count(b": public RegisterBase {"),
        "field_type_count": descriptor.count(b": public FieldBase {"),
        "register_type_codegen_bytes": register_bytes,
        "parent_codegen_bytes": parent_bytes,
        "runtime_bytes": runtime_bytes,
        "stub_bytes": stub_bytes,
        "schema_bytes": schema_bytes,
        "support_bytes": _du(gen) - register_bytes - parent_bytes - runtime_bytes - stub_bytes - schema_bytes,
    }


def _build(gen: Path) -> dict:
    import pybind11

    env = {**os.environ, "pybind11_DIR": pybind11.get_cmake_dir()}
    build = gen / "build"
    subprocess.run(
        [
            "cmake",
            "-S",
            str(gen),
            "-B",
            str(build),
            f"-DPython_EXECUTABLE={sys.executable}",
            "-DCMAKE_BUILD_TYPE=Release",
        ],
        check=True,
        capture_output=True,
        env=env,
    )
    # Fresh helper process so ru_maxrss(children) is this build's peak, not a running max.
    out = subprocess.run(
        [sys.executable, "-c", _BUILD_HELPER, "cmake", "--build", str(build), "-j", str(os.cpu_count())],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout
    h = json.loads(out.strip().splitlines()[-1])
    if h["rc"]:
        raise RuntimeError(h["err"])
    so = next(build.rglob("*.so"))
    shutil.copy(so, gen / "soc")
    return {
        "build_wall_s": h["wall"],
        "build_cpu_s": h["cpu"],
        "compiler_peak_rss": _to_bytes(h["maxrss"]),
        "so_bytes": so.stat().st_size,
    }


_CHILD = r"""
import json, os, subprocess, sys, time
gen, expr, mode = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path[:0] = [gen, sys.argv[4]]
def rss(): return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) * 1024
import peakrdl_pybind11.runtime  # not part of the generated module's own cost
t = time.perf_counter(); import soc; imp = time.perf_counter() - t
t = time.perf_counter(); s = soc.create(); cr = time.perf_counter() - t
s.attach_master(soc.MockMaster() if mode == "native" else soc.wrap_master(__import__("peakrdl_pybind11.masters", fromlist=["x"]).MockMaster()))
reg = eval(expr)
N = 100000
def best(fn):
    out = []
    for _ in range(3):
        t = time.perf_counter()
        for _ in range(N): fn()
        out.append((time.perf_counter() - t) / N)
    return min(out)
rd = best(reg.read)
wr = best(lambda: reg.write(0x12345678))
print(json.dumps({"import_s": imp, "create_s": cr, "rss_bytes": rss(), "read_us": rd * 1e6, "write_us": wr * 1e6}))
"""


def _runtime(gen: Path, expr: str, mode: str) -> dict:
    cmd = [sys.executable, "-c", _CHILD, str(gen), expr, mode, str(REPO / "src")]
    subprocess.run(cmd, check=True, capture_output=True)  # warm: compile .pyc, page in .so
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return json.loads(out.strip().splitlines()[-1])


_DATA_CHILD = r"""
import json, os, subprocess, sys, time
sys.path.insert(0, sys.argv[3])
t = time.perf_counter()
from peakrdl_pybind11.datadriven import create, load_database
from peakrdl_pybind11.masters import MockMaster
package_import = time.perf_counter() - t
t = time.perf_counter(); db = load_database(sys.argv[1]); load_s = time.perf_counter() - t
t = time.perf_counter(); s = create(db, master=MockMaster()); create_s = time.perf_counter() - t
t = time.perf_counter(); reg = eval(sys.argv[2]); first_access = time.perf_counter() - t
exec("def read_access(): return " + sys.argv[2] + ".read()")
exec("def write_access(): " + sys.argv[2] + ".write(0x12345678)")
N = 100000
def best(fn, repetitions=N):
    values = []
    for _ in range(3):
        t = time.perf_counter()
        for _ in range(repetitions): fn()
        values.append((time.perf_counter() - t) / repetitions)
    return min(values) * 1e6
read_us, write_us = best(read_access), best(write_access)
extra = {}
if sys.argv[4] == "memrich":
    import numpy as np
    t = time.perf_counter(); ram = s.ram; bank = s.banks[1][1]
    extra["first_mem_access_s"] = time.perf_counter() - t
    probe_index, bank_index = len(ram) - 1, len(bank) - 1
    def mem_read(): return s.ram[probe_index]
    def mem_write(): s.ram[probe_index] = 0x12345678
    def array_read(): return s.banks[1][1][bank_index]
    def array_write(): s.banks[1][1][bank_index] = 0x12345678
    extra.update(mem_read_us=best(mem_read), mem_write_us=best(mem_write),
                 mem_array_read_us=best(array_read), mem_array_write_us=best(array_write),
                 mem_entries=len(ram), mem_array_entries=len(bank))
    expected = np.arange(4096, dtype=np.uint32)
    ram[:4096] = expected
    assert np.array_equal(ram[:4096], expected)
    extra["mem_slice_4096_s"] = best(lambda: s.ram[:4096], repetitions=30) / 1e6
rss = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) * 1024
print(json.dumps({"import_s": package_import + load_s, "package_import_s": package_import,
                  "load_s": load_s, "create_s": create_s, "first_access_s": first_access,
                  "rss_bytes": rss, "read_us": read_us, "write_us": write_us, **extra}))
"""


def _runtime_data(gen: Path, expr: str, shape: str = "") -> dict:
    cmd = [sys.executable, "-c", _DATA_CHILD, str(gen), expr, str(REPO / "src"), shape]
    subprocess.run(cmd, check=True, capture_output=True)
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def _data_driven_baseline(shape: str, n: int) -> dict:
    """Lower-bound floor: bare dict lookup + Python callback, no tree traversal or field decode.

    Not a stand-in for PeakRDL-PyRAL (repo measured ~0.55 us there); it bounds what any
    data-driven design can reach before typed-wrapper overhead is added.
    """
    t = time.perf_counter()
    regs = {i * 4: (f"r{i % REGS_PER_BLOCK}", ((0, 8), (8, 8), (16, 8), (24, 8))) for i in range(n)}
    build_s = time.perf_counter() - t
    mem: dict[int, int] = {}

    def read(addr: int) -> int:
        regs[addr]
        return mem.get(addr, 0)

    def write(addr: int, val: int) -> None:
        regs[addr]
        mem[addr] = val

    addr, reps = (n - 1) * 4, 100000
    t = time.perf_counter()
    for _ in range(reps):
        read(addr)
    rd = (time.perf_counter() - t) / reps
    t = time.perf_counter()
    for _ in range(reps):
        write(addr, 1)
    wr = (time.perf_counter() - t) / reps
    return {"dd_build_s": build_s, "dd_read_us": rd * 1e6, "dd_write_us": wr * 1e6}


def measure(shape: str, n: int, build: bool, mode: str, backend: str = "native") -> dict:
    work = Path(tempfile.mkdtemp(prefix=f"scaling_{shape}_{n}_"))
    try:
        rdl, expr = make_rdl(shape, n, backend=backend)
        (work / "top.rdl").write_text(rdl)
        gen = work / "gen"
        e = json.loads(
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    _EXPORT_CHILD,
                    str(work / "top.rdl"),
                    str(gen),
                    str(REPO / "src"),
                    backend,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.strip()
            .splitlines()[-1]
        )
        res: dict = {
            "shape": shape,
            "n": n,
            "backend": backend,
            "export_s": e["export_s"],
            "gen_bytes": _du(gen),
            "export_peak_rss": _to_bytes(e["maxrss"]),
            "compile_s": e["compile_s"],
            "export_extra_peak_rss": _to_bytes(e["export_extra_maxrss"]),
        }
        if backend == "data":
            res.update({key: e[key] for key in ("register_count", "type_count", "table_bytes")})
            res.update(_runtime_data(gen, expr, shape))
        else:
            res.update(_source_sizes(gen))
            if build and shape != "memrich":
                res.update(_build(gen))
                res.update(_runtime(gen, expr, mode))
            res.update(_data_driven_baseline(shape, n))
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check(results: list[dict], baseline: list[dict] | None, args: argparse.Namespace) -> list[str]:
    fails: list[str] = []
    for shape in SHAPES:
        rows = sorted((r for r in results if r["shape"] == shape), key=lambda r: r["n"])
        if len(rows) < 2:
            continue
        for k in (
            "read_us",
            "write_us",
            "mem_read_us",
            "mem_write_us",
            "mem_array_read_us",
            "mem_array_write_us",
            "mem_slice_4096_s",
        ):
            have = [r for r in rows if k in r]
            if len(have) < 2:
                continue
            lo, hi = have[0], have[-1]
            if hi[k] > args.latency_ratio * lo[k]:
                unit = "s" if k.endswith("_s") else "us"
                fails.append(f"{shape}: {k} {lo[k]:.3g} -> {hi[k]:.3g} {unit} (> {args.latency_ratio}x)")
        for k in () if args.backend == "data" else FLAT_METRICS.get(shape, ()):
            have = [r for r in rows if k in r]
            if len(have) < 2:
                continue
            lo, hi = have[0], have[-1]
            if hi[k] > args.flat_ratio * lo[k]:
                fails.append(
                    f"{shape}: {k} grew {lo[k]} -> {hi[k]} (> {args.flat_ratio}x) with instance count"
                )
        if shape == "memrich" and args.backend == "data":
            for key, floor in (("import_s", 0.0), ("create_s", 0.001), ("rss_bytes", 0.0)):
                lo, hi = rows[0], rows[-1]
                if hi[key] > args.flat_ratio * max(lo[key], floor):
                    fails.append(f"memrich: {key} grew {lo[key]:.3g} -> {hi[key]:.3g} (> {args.flat_ratio}x)")
    for r in results:
        if r.get("n", 0) >= 1_000_000:
            if r.get("create_s", 0) > args.max_create_s:
                fails.append(f"{r['shape']} n={r['n']}: create_s {r['create_s']:.2f} > {args.max_create_s}")
            if r.get("rss_bytes", 0) > args.max_rss_gb * 2**30:
                fails.append(
                    f"{r['shape']} n={r['n']}: rss {r['rss_bytes'] / 2**30:.2f} GB > {args.max_rss_gb}"
                )
        if r.get("backend") == "data":
            for key, limit in (
                ("export_s", 60.0),
                ("import_s", 2.0),
                ("read_us", 3.0),
                ("write_us", 3.0),
                ("gen_bytes", 50_000_000),
            ):
                if r[key] > limit:
                    fails.append(f"{r['shape']} n={r['n']}: {key} {r[key]:.3g} > {limit}")
            if r["shape"] == "memrich":
                for key, limit in (
                    ("mem_read_us", 3.0),
                    ("mem_write_us", 3.0),
                    ("mem_array_read_us", 3.0),
                    ("mem_array_write_us", 3.0),
                    ("mem_slice_4096_s", 0.05),
                ):
                    if r[key] > limit:
                        fails.append(f"memrich n={r['n']}: {key} {r[key]:.3g} > {limit}")
    # Register-type codegen is a hard gate above. Total flat output still
    # grows with parent classes and per-path runtime/stub/schema data.
    flat = sorted(
        (r for r in results if r["shape"] == "flat" and r.get("backend") != "data"), key=lambda r: r["n"]
    )
    if len(flat) >= 2:
        grew = flat[-1]["gen_bytes"] > args.flat_ratio * flat[0]["gen_bytes"]
        if grew:
            print(
                f"XFAIL: flat total gen_bytes {flat[0]['gen_bytes']} -> {flat[-1]['gen_bytes']} "
                "(remaining: regfile/addrmap classes, per-path metadata/schema; see source byte breakdown)"
            )
        else:
            fails.append("XPASS: flat total gen_bytes is now flat; promote the total-size gate")
    if baseline:
        base = {(r.get("backend", "native"), r["shape"], r["n"]): r for r in baseline}
        for r in results:
            b = base.get((r.get("backend", "native"), r["shape"], r["n"]))
            for k in REGRESS_METRICS:
                if b and k in b and k in r and r[k] > args.regress_ratio * max(b[k], 1e-3):
                    fails.append(
                        f"{r['shape']} n={r['n']}: {k} {b[k]:.3g} -> {r[k]:.3g} (> {args.regress_ratio}x baseline)"
                    )
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--backend",
        choices=("native", "data"),
        default="native",
        help="data exports a compact database and measures build-free Python-master runtime",
    )
    ap.add_argument("--shapes", nargs="+", choices=SHAPES, default=list(SHAPES))
    ap.add_argument("--sizes", type=int, nargs="+", default=[1024, 16384])
    ap.add_argument("--build", action="store_true", help="also compile and measure runtime (slow for flat)")
    ap.add_argument(
        "--build-max-flat",
        type=int,
        default=1024,
        help="skip --build for flat shape above this N (parent classes still scale with instances)",
    )
    ap.add_argument("--master", choices=("native", "python"), default="native")
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--check", type=Path, nargs="?", const=Path(), help="gate on ratios; optional baseline JSON"
    )
    ap.add_argument("--latency-ratio", type=float, default=1.2)
    ap.add_argument("--flat-ratio", type=float, default=1.5)
    ap.add_argument("--regress-ratio", type=float, default=1.5)
    ap.add_argument("--max-create-s", type=float, default=1.0, help="sanity bound at N >= 1M")
    ap.add_argument("--max-rss-gb", type=float, default=1.0, help="sanity bound at N >= 1M")
    args = ap.parse_args()

    results = []
    for shape in args.shapes:
        for n in args.sizes:
            if shape == "replicated" and n < REGS_PER_BLOCK * N_TYPES:
                continue
            do_build = args.build and shape != "memrich" and not (shape == "flat" and n > args.build_max_flat)
            r = measure(shape, n, do_build, args.master, args.backend)
            results.append(r)
            print(json.dumps(r), flush=True)
    if args.out:
        args.out.write_text(json.dumps(results, indent=1))
    if args.check is not None:
        baseline = json.loads(args.check.read_text()) if args.check != Path() else None
        fails = check(results, baseline, args)
        for f in fails:
            print("FAIL:", f)
        return 1 if fails else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
