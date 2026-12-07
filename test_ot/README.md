# test_ot — PeakRDL-pybind11 on the OpenTitan SoC

End-to-end test that generates a PyBind11 module covering the full register
space of OpenTitan's `top_earlgrey` SoC (48 modules and 3,504 registers at
OpenTitan revision 269ce1b, December 2026).

OpenTitan describes registers in its own HJSON format (consumed by
`util/reggen/`), not SystemRDL. This directory bridges that gap:

```
opentitan/ ── shallow git clone of lowRISC/opentitan
hjson_to_rdl.py ── walks every module in top_earlgrey.gen.hjson, parses each
                   IP via reggen.IpBlock, emits one big top_earlgrey.rdl
top_earlgrey.rdl ── auto-generated SystemRDL covering the full SoC
run_export.py ── runs Pybind11Exporter with --split-by-hierarchy
output/ ── generated C++ + CMake + .pyi ready to `pip install`
```

## Reproduce

```bash
# from repo root, with the project venv active and reggen deps installed
cd test_ot
git clone --depth 1 https://github.com/lowRISC/opentitan.git   # ~320 MB
uv pip install hjson semantic_version mistletoe pydantic mako
python3 hjson_to_rdl.py        # writes top_earlgrey.rdl
python3 run_export.py          # writes output/
cd output
CMAKE_BUILD_PARALLEL_LEVEL=$(sysctl -n hw.ncpu) pip install .   # 6 m 49 s on an M3 Max
cd ..
python3 smoke_test.py     # round-trip writes/reads on uart, aes, gpio, i2c, hmac, rv_timer (see note below)
```

## Timings

Measured on December 6, 2026 on an Apple M3 Max (14 cores) with Apple clang
21, CPython 3.13.2 and pip's isolated build environment (scikit-build-core
1.1.2, pybind11 3.1.0), against OpenTitan revision 269ce1b and
PeakRDL-pybind11 main 53df797 with #149 and #150 merged. Single end-to-end
run from a clean output dir, except where a median is noted:

| stage | time |
|---|---|
| `hjson_to_rdl.py` (parse 48 IPs → 37k-line RDL) | 1.0 s |
| `run_export.py` (RDL → 106k-line descriptors header + 32 split bindings) | 4.6 s (1.7 s SystemRDL compile, 0.7 s export) |
| `pip install .` of the generated module | **6 m 49 s** (774 s CPU; the largest compiler process peaked at 9.2 GB RSS) |
| `import top_earlgrey` (fresh process after a warm-up import, median of 5) | 0.18 s; 0.24 s including the `peakrdl_pybind11` runtime import |
| `top_earlgrey.create()` | 0.6 ms |
| `smoke_test.py` (6 IPs round-tripped) | 0.45 s, with `soc.gpio` renamed to `soc.gpio0` |
| `bench_masters.py` (100 k cached `reg.write`+`reg.read`, median of 3 runs) | 1.45 µs per write+read with the generated `MockMaster`, 1.70 µs `CallbackMaster`, 3.95 µs `wrap_master(MockMaster())` |

Current OpenTitan names the GPIO instances `gpio0` and `gpio1`, so the
unmodified `smoke_test.py` stops with `AttributeError` at `soc.gpio`.

Generated artifacts:

| artifact | size |
|---|---|
| `top_earlgrey.rdl` | ~37 k lines |
| `top_earlgrey_descriptors.hpp` | ~106 k lines, 2,463 register classes (one per structural register type, for 3,504 registers), 62 node classes |
| `top_earlgrey_bindings_*.cpp` (32 split files plus the main bindings file) | ~37 k lines total |
| compiled `_top_earlgrey_native.*.so` | 75 MB (14.6 MB wheel) |

## Build-time scaling

`bench_scaling.py` synthesises an RDL with N registers (each with
8 fields, grouped 32 per regfile so `--split-by-hierarchy` produces real
parallelism) and times `uv pip install`. The synthetic registers are
structurally identical, so the exporter emits one shared register class:
these times measure parent classes and per-instance metadata, not per-type
compile cost. Same machine and date:

| N regs | install time | `.so` |
|------:|------:|------:|
| 50    | 5.3 s | 0.5 MB |
| 200   | 5.6 s | 0.6 MB |
| 500   | 6.8 s | 0.8 MB |
| 1000  | 9.0 s | 1.2 MB |

top_earlgrey, with 2,463 distinct register types, took 6 m 49 s: distinct
register types, more than the register count, drive native build time.

### What changed vs the first version

Historical, measured in April 2026 on an Apple M1 (8 cores) with the
OpenTitan of that time (44 modules, 2,611 registers) and an exporter that
still emitted one class per register instance; not comparable with the
tables above. The first run of this directory took **21 m 11 s** to install
top_earlgrey because `pybind11_add_module()` enables `-O3 -flto=full` by
default, and full-LTO link of 2,611 register classes is the bulk of
that. The CMake template now passes `NO_EXTRAS` to suppress that
default, re-adds `-fvisibility=hidden`, strips symbols at link time,
and uses a precompiled header for the giant descriptors header. Net:
**21 m 11 s → 2 m 45 s** (~8× faster) on that machine. The resulting `.so`
was larger (91 MB vs 69 MB) because LTO no longer de-duped template
instantiations, but for a development-iteration toolchain that's a fine
trade — recover the size with LTO when you actually ship.

If a future user actually needs LTO/`-O3` (e.g. embedding the bindings
in a hot path that doesn't cross the Python boundary), there's an opt-in:

```bash
pip install . -C cmake.define.PEAKRDL_PYBIND_O3=ON
# (and re-enable LTO via CMAKE_INTERPROCEDURAL_OPTIMIZATION if desired)
```

## Comparison with PeakRDL-PyRAL

[PeakRDL-PyRAL](https://github.com/SystemRDL/PeakRDL-PyRAL) is a pure-Python
register abstraction layer that targets the same problem space — generate a
typed Python view of an RDL register map, attach a HW I/O callback, do
read/write/field operations. The same `top_earlgrey.rdl` (37 k lines, 3,504
registers) was exported through PeakRDL-PyRAL 1.1.0 (runtime 1.1.0) and both
PeakRDL-pybind11 backends on the same M3 Max and date. Export times follow a
shared 1.7 s SystemRDL compile. Imports were timed in fresh processes after a
warm-up import (median of 5). Round trips are `write(0x42)` + `read()` on a
cached `uart0.INTR_ENABLE` reference, 10,000 per run, median of 5 runs:

| metric | PeakRDL-PyRAL | PeakRDL-pybind11 native | PeakRDL-pybind11 data backend |
|---|---|---|---|
| Export time | **0.07 s** | 0.72 s | 0.14 s |
| Build/install | **none** (pure Python) | 6 m 49 s | **none** (NumPy tables) |
| Output footprint | 2.5 MB (`.py` + 696 KB SQLite db + 1.8 MB `.pyi`) | 75 MB `.so` (14.6 MB wheel) | **79 KB** `registers.npz` |
| Import | **0.004 s** | 0.18 s (0.24 s with the runtime) | 0.06 s |
| `get_ral()` / `create()` / `load()` | **0.34 ms** | 0.63 ms | 1.6 ms |
| 10 000 round-trips, Python HW callback | **6.8 ms (0.68 µs each)** | 16.3 ms (1.63 µs each) `CallbackMaster`; 38.7 ms (3.87 µs each) `wrap_master(MockMaster())` | 7.9 ms (0.79 µs each) plain Python master; 8.6 ms (0.86 µs each) `MockMaster` |
| 10 000 round-trips, compiled master | n/a | 14.0 ms (1.40 µs each) generated `MockMaster`; 14.2 ms (1.42 µs each) `NativeMockMaster` | **9.3 ms (0.93 µs each)** `NativeMockMaster` |
| Generated artifact format | SQLite-backed registry, late-bound types | C++ classes + pybind11 wrappers | NumPy type/edge tables, lazy proxies |

**Why PyRAL leads on Python-callback throughput.** The native backend crosses
the Python ↔ C++ boundary on every access (Python `reg.write()` → C++), and a
Python master adds a second crossing through the pybind11 trampoline
(→ Python `WrappedMaster.write()`); with a dictionary-backed mock those
crossings dominate. PyRAL stays in pure Python the whole way. So does the
data backend, which was within 16% of PyRAL per round trip here (0.79 µs
against 0.68 µs) while checking each access against the database's access
policy.

**Where PeakRDL-pybind11 still has the edge.**

- **C++ master integration.** When the master is also C++ (a real bus driver,
  an OpenOCD/JTAG bridge, an mmap'd peripheral region in a C extension), the
  trampoline cost vanishes: 1.40 µs per round trip with the generated
  `MockMaster` against 3.87 µs through `wrap_master()`. Each Python-to-C++
  register call still costs more than a PyRAL access, so the gain is relative
  to Python masters, not to PyRAL.
- **Static typing in C++.** The generated descriptor header gives you typed
  C++ classes you can use from other C++ code, not just from Python.
- **Reference-stable hierarchy.** Each register/regfile/addrmap is a real
  C++ object; `set_offset()` rewrites in-place and pybind11 references stay
  valid.

**Where a build-free layer (PeakRDL-PyRAL or the data backend) is the obvious choice.**

- Iterating on RDL design: about 2 s from RDL (1.7 s of it SystemRDL compile)
  against a 6 m 49 s native rebuild of top_earlgrey here.
- Distribution: `pip install` of a small wheel is far simpler than shipping a
  platform-specific 75 MB `.so` per Python version.
- All-Python test setups, CI, notebooks, exploration.

In short: with a Python I/O callback, PyRAL had the lowest per-access cost and
import time in this run, and the data backend was close behind with the
smallest artifact. The native backend pays a per-chip build and a
Python-to-C++ crossing per access in exchange for typed C++ classes and the
richer generated runtime. The tools point at meaningfully different
deployment shapes.

## Conversion notes / known simplifications

- **Multiregs** are expanded by reggen's `flat_regs`, so each replica becomes
  a discrete RDL register.
- **Windows** (memory regions) are *not* emitted. Only register entries are
  exported. Adding `mem` definitions for windows would be the next step.
- **Aliases** are ignored (reggen exposes them as separate registers via
  `flat_regs`).
- **Reg widths** are rounded up to the next power of two (>= 8) because
  SystemRDL requires `regwidth` to be a power of two; OpenTitan often uses
  9-, 11-, 13-bit interrupt registers.
- **Address spaces.** A module's base address is taken from the first
  non-empty entry across all `addr_spaces`. Modules with no base in any
  space are skipped (none in earlgrey, currently).
- **Empty register blocks.** Some IPs (e.g. `rv_dm`'s `dbg`/`dmi`) have
  reg-block entries with zero registers; those are skipped, with a
  placeholder register added if the whole IP would otherwise be empty.
- **swaccess mapping** uses the table at the top of `hjson_to_rdl.py`. A few
  exotic OpenTitan modes (`rw0c`, `r0w1c`) are approximated to the closest
  SystemRDL semantics (`woclr`).
## Why we don't use HEP-SoC/PeakRDL-opentitan

`peakrdl-opentitan` exists ([HEP-SoC/PeakRDL-opentitan](https://github.com/HEP-SoC/PeakRDL-opentitan))
and does HJSON ↔ SystemRDL conversion — in principle exactly what we
need. In practice (observed in April 2026 against the OpenTitan of that
time; not re-run since), only ~5 of top_earlgrey's ~36 unique IP types
survived its importer:

- `TypeError: expected string or bytes-like object, got 'bool'` in
  `create_signal_definition` for any IP with bool-typed alert/intr
  signal entries (most IPs)
- `RDLCompileError: High bit … exceeds MSb of parent register` for
  multiregs wider than the parent (rv_plic, csrng, pattgen, …)
- `KeyError: 'name'` on certain register descriptors (hmac)
- The 0.0.1 wheel is also missing `sig_props.rdl` — would need a
  manual copy from the source repo.

`build_ot.py` in this directory is the alternative pipeline using their
importer; in April 2026 it succeeded on 11/44 module instances. Until those
upstream bugs are fixed it isn't a viable replacement, so the supported path
remains `hjson_to_rdl.py` (which uses OpenTitan's own `reggen.IpBlock`
parser and handled all 48 modules at revision 269ce1b).

## Exporter fixes that landed alongside this work

The first version of this directory needed three workarounds. They have all
been fixed upstream in PeakRDL-pybind11:

1. **Class-name collisions across IPs** — the exporter now derives every
   C++ class name from the node path (e.g. `top_earlgrey__uart0__INTR_STATE_t`)
   instead of the raw `inst_name`, so reusing register names like
   `INTR_STATE` across IPs no longer redefines the same class.
2. **Install layout** — the generated wheel now ships as a real Python
   package at `<soc_name>/__init__.py` plus the native `.so` in the same
   directory, so `import <soc_name>` works after a vanilla `pip install .`.
3. **Master lifetime** — `attach_master` uses `py::keep_alive<1, 2>` to tie
   the master object's Python lifetime to the SoC's, so passing an inline
   temporary like `soc.attach_master(wrap_master(MockMaster()))` no longer
   segfaults on the next register access.

## Why this isn't checked in upstream OpenTitan

OpenTitan ships its own register tooling and does not publish SystemRDL
output, so any user wanting to drive PeakRDL exporters at the OT register
space has to bridge HJSON → RDL themselves. This script is one such bridge,
intentionally pragmatic and lossy.
