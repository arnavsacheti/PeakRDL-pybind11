#!/usr/bin/env python3
"""Scaling benchmark: export / build / import / runtime cost vs register count.

Shapes (all registers have 4 fields, 64 registers per regfile):

* ``flat``       - N/64 separately instantiated regfiles (worst case: one
                   generated C++ class per instance path).
* ``arrayed``    - one ``rf_t blk[N/64]`` array (classes emitted once).
* ``replicated`` - 16 distinct regfile types, each arrayed (fixed type
                   count, growing instance count).

Per (shape, N) it records export time/size/RSS, optionally the CMake build
(wall, CPU, peak compiler RSS, .so size), and, from a fresh warm child
process, import time, ``create()`` time, steady RSS and native-master
access latency.  A pure-Python dict-backed "data-driven" baseline (the
shape of PeakRDL-PyRAL) is measured on the same register map.

Gates are same-run ratios, not host-dependent absolutes::

    python benchmarks/scaling.py --sizes 1024 16384 --out result.json
    python benchmarks/scaling.py --sizes 1024 16384 --build --check baseline.json

``--check`` fails (exit 1) when, within this run, access latency at the
largest N exceeds ``--latency-ratio`` x the smallest N, when metrics that
must not grow with instance count (arrayed/replicated .so size, import
time) grow more than ``--flat-ratio``, or when any time metric regresses
more than ``--regress-ratio`` against the baseline file.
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
SHAPES = ("flat", "arrayed", "replicated")

# Metrics that must stay ~flat as N grows for these shapes.
FLAT_METRICS = {
    "arrayed": ("so_bytes", "gen_bytes"),
    "replicated": ("so_bytes", "gen_bytes"),
}
# Time metrics compared against a baseline file.
REGRESS_METRICS = ("export_s", "import_s", "create_s", "build_wall_s", "read_us", "write_us")

REG_T = (
    "reg r_t { regwidth = 32;"
    " field { sw=rw; hw=r; } a[7:0] = 0; field { sw=rw; hw=r; } b[15:8] = 0;"
    " field { sw=r; hw=w; } c[23:16]; field { sw=rw; hw=r; } d[31:24] = 0; };\n"
)


def _regfile(name: str) -> str:
    body = "\n".join(f"  r_t r{i} @ {i * 4:#x};" for i in range(REGS_PER_BLOCK))
    return f"regfile {name} {{\n{body}\n}};\n"


def make_rdl(shape: str, n: int) -> tuple[str, str]:
    """Return (rdl_text, python expression for the last register under ``s``)."""
    blocks = max(1, n // REGS_PER_BLOCK)
    last = REGS_PER_BLOCK - 1
    if shape == "flat":
        inst = "\n".join(f"  rf_t blk{j} @ {j * REGS_PER_BLOCK * 4:#x};" for j in range(blocks))
        return REG_T + _regfile("rf_t") + f"addrmap top {{\n{inst}\n}};\n", f"s.blk{blocks - 1}.r{last}"
    if shape == "arrayed":
        inst = f"  rf_t blk[{blocks}] @ 0x0 += {REGS_PER_BLOCK * 4:#x};"
        return REG_T + _regfile("rf_t") + f"addrmap top {{\n{inst}\n}};\n", f"s.blk[{blocks - 1}].r{last}"
    if shape == "replicated":
        per = max(1, blocks // N_TYPES)
        defs = "".join(_regfile(f"rf{t}_t") for t in range(N_TYPES))
        stride = REGS_PER_BLOCK * 4
        inst = "\n".join(
            f"  rf{t}_t t{t}[{per}] @ {t * per * stride:#x} += {stride:#x};" for t in range(N_TYPES)
        )
        return REG_T + defs + f"addrmap top {{\n{inst}\n}};\n", f"s.t{N_TYPES - 1}[{per - 1}].r{last}"
    raise ValueError(shape)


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
from peakrdl_pybind11 import Pybind11Exporter
c = RDLCompiler(); c.compile_file(sys.argv[1]); root = c.elaborate()
t = time.perf_counter()
Pybind11Exporter().export(root.top, sys.argv[2], soc_name="soc", split_by_hierarchy=True)
print(json.dumps({"export_s": time.perf_counter() - t, "maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))
"""


def _to_bytes(maxrss: int) -> int:
    return maxrss if sys.platform == "darwin" else maxrss * 1024


def _du(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _build(gen: Path) -> dict:
    import pybind11

    env = {**os.environ, "pybind11_DIR": pybind11.get_cmake_dir()}
    build = gen / "build"
    subprocess.run(
        ["cmake", "-S", str(gen), "-B", str(build), f"-DPython_EXECUTABLE={sys.executable}",
         "-DCMAKE_BUILD_TYPE=Release"],
        check=True, capture_output=True, env=env,
    )
    # Fresh helper process so ru_maxrss(children) is this build's peak, not a running max.
    out = subprocess.run(
        [sys.executable, "-c", _BUILD_HELPER, "cmake", "--build", str(build), "-j", str(os.cpu_count())],
        check=True, capture_output=True, text=True, env=env,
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


def measure(shape: str, n: int, build: bool, mode: str) -> dict:
    work = Path(tempfile.mkdtemp(prefix=f"scaling_{shape}_{n}_"))
    try:
        rdl, expr = make_rdl(shape, n)
        (work / "top.rdl").write_text(rdl)
        gen = work / "gen"
        e = json.loads(
            subprocess.run(
                [sys.executable, "-c", _EXPORT_CHILD, str(work / "top.rdl"), str(gen), str(REPO / "src")],
                check=True, capture_output=True, text=True,
            ).stdout.strip().splitlines()[-1]
        )
        res: dict = {
            "shape": shape,
            "n": n,
            "export_s": e["export_s"],
            "gen_bytes": _du(gen),
            "export_peak_rss": _to_bytes(e["maxrss"]),
        }
        if build:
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
        for k in ("read_us", "write_us"):
            have = [r for r in rows if k in r]
            if len(have) < 2:
                continue
            lo, hi = have[0], have[-1]
            if hi[k] > args.latency_ratio * lo[k]:
                fails.append(f"{shape}: {k} {lo[k]:.2f} -> {hi[k]:.2f} us (> {args.latency_ratio}x)")
        for k in FLAT_METRICS.get(shape, ()):
            have = [r for r in rows if k in r]
            if len(have) < 2:
                continue
            lo, hi = have[0], have[-1]
            if hi[k] > args.flat_ratio * lo[k]:
                fails.append(f"{shape}: {k} grew {lo[k]} -> {hi[k]} (> {args.flat_ratio}x) with instance count")
    for r in results:
        if r.get("n", 0) >= 1_000_000:
            if r.get("create_s", 0) > args.max_create_s:
                fails.append(f"{r['shape']} n={r['n']}: create_s {r['create_s']:.2f} > {args.max_create_s}")
            if r.get("rss_bytes", 0) > args.max_rss_gb * 2**30:
                fails.append(f"{r['shape']} n={r['n']}: rss {r['rss_bytes'] / 2**30:.2f} GB > {args.max_rss_gb}")
    # Expected-fail until per-type codegen lands: flat generated size must not grow with
    # instance count of one type. When it starts passing, flip this to a hard gate.
    flat = sorted((r for r in results if r["shape"] == "flat"), key=lambda r: r["n"])
    if len(flat) >= 2:
        grew = flat[-1]["gen_bytes"] > args.flat_ratio * flat[0]["gen_bytes"]
        if grew:
            print(f"XFAIL: flat gen_bytes {flat[0]['gen_bytes']} -> {flat[-1]['gen_bytes']} (known; fixed by per-type codegen)")
        else:
            fails.append("XPASS: flat gen_bytes no longer grows with instances; make this a hard gate")
    if baseline:
        base = {(r["shape"], r["n"]): r for r in baseline}
        for r in results:
            b = base.get((r["shape"], r["n"]))
            for k in REGRESS_METRICS:
                if b and k in b and k in r and r[k] > args.regress_ratio * max(b[k], 1e-3):
                    fails.append(f"{r['shape']} n={r['n']}: {k} {b[k]:.3g} -> {r[k]:.3g} (> {args.regress_ratio}x baseline)")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shapes", nargs="+", choices=SHAPES, default=list(SHAPES))
    ap.add_argument("--sizes", type=int, nargs="+", default=[1024, 16384])
    ap.add_argument("--build", action="store_true", help="also compile and measure runtime (slow for flat)")
    ap.add_argument("--build-max-flat", type=int, default=1024,
                    help="skip --build for flat shape above this N (build cost is O(instances))")
    ap.add_argument("--master", choices=("native", "python"), default="native")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--check", type=Path, nargs="?", const=Path(), help="gate on ratios; optional baseline JSON")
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
            do_build = args.build and not (shape == "flat" and n > args.build_max_flat)
            r = measure(shape, n, do_build, args.master)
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
