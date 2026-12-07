# Compilation Performance Optimizations

This document describes what determines the build time of a generated native module and the options that reduce it.

All numbers below were measured on December 6, 2026 on an Apple M3 Max (14 cores, macOS 27, Apple clang 21, CMake 4.4.4, pybind11 3.1.0, CPython 3.13.2) at main 53df797 with #149 and #150 merged. Each is the median of three clean `-DCMAKE_BUILD_TYPE=Release` CMake builds with `cmake --build -j 14` unless noted. They are host measurements, not guarantees.

## What costs build time

A native export is a CMake project that compiles pybind11 bindings for the register map. Its build cost follows the number of C++ classes the export contains:

- **Structural register types.** The exporter emits one C++ class and one binding per structural register type (same fields, widths, access and resets), not one per register instance; instance names and offsets are constructor arguments. Before #143 (released in 0.9.0) every register instance had its own class.
- **Parent classes and per-path metadata.** Regfile and addrmap classes, runtime metadata, stubs and the offline schema still follow instance paths. Parent classes are bound in the main bindings file.

Measured with `benchmarks/scaling.py` (medians committed in `benchmarks/baselines/scaling.json`) and, for the last row, `benchmarks/rdl_files/realistic_mcu.rdl`:

| Design | Register types | `.so` | Build | Peak compiler RSS |
|--------|---------------:|------:|------:|------------------:|
| Flat: 1,024 registers in 16 separately instantiated blocks | 1 | 1.0 MB | 6.3 s | 0.83 GB |
| Same flat design before per-type sharing (4415133, v0.8.5 + #141; committed baseline 2d847e7, not re-measured) | one per instance | 52 MB | 102 s | 3.7 GB |
| Arrayed: 16,384 or 1,048,576 registers in one block array | 1 | 0.47 MB | 3.7-3.8 s | 0.51 GB |
| Replicated: 16 block types, 1,024 to 1,048,576 registers | 1 | 1.3 MB | 9.0-9.5 s | 1.1 GB |
| `realistic_mcu.rdl`: 288 registers in 26 top-level blocks | 117 | 6.2 MB | 28.9 s | 2.8 GB |

The scaling shapes export with `--split-by-hierarchy`; the realistic MCU row uses the default `--split-bindings 100`. For maps with many register paths, the build-free data backend avoids the per-chip build entirely (`--backend data`, or `--backend auto` above 5,000 distinct register paths); see [choosing a backend](docs/concepts/backends.rst).

## Options in the generated CMake project

1. **No LTO, `-O1` by default.** `pybind11_add_module(... NO_EXTRAS)` drops pybind11's default `-flto` and `-O3`. The module compiles at `-O1` in every build type, with `-fvisibility=hidden`, and symbols are stripped outside Debug builds. `-DPEAKRDL_PYBIND_O3=ON` selects `-O3` (`/O2` on MSVC).
2. **Precompiled descriptors header.** `<soc>_descriptors.hpp` is precompiled once and reused by every bindings file. `-DPEAKRDL_PYBIND_PCH=OFF` disables it.
3. **Binding splitting.**
   - `--split-bindings N` (default 100): when the export has more than N structural register types, their bindings are spread over files of N types each (`<soc>_bindings_K.cpp`). `0` keeps a single bindings file.
   - `--split-by-hierarchy`: one bindings file per addrmap/regfile group; each register type is bound with its first instance's group.
4. **Parallel builds.** Split files compile in parallel: `CMAKE_BUILD_PARALLEL_LEVEL=$(nproc) pip install .`, or `cmake --build build -j`.

```bash
# Generate with hierarchical splitting
peakrdl pybind11 large_design.rdl -o output --split-by-hierarchy

# Or with register-type count splitting
peakrdl pybind11 large_design.rdl -o output --split-bindings 50

# Build with parallel compilation
cd output
CMAKE_BUILD_PARALLEL_LEVEL=$(nproc) pip install .
```

## Measured effect of each option

| Configuration | `realistic_mcu.rdl` (288 registers, 117 types) | Flat 1,024 registers (1 type) |
|---------------|-----------------------------------------------:|------------------------------:|
| Default: `--split-bindings 100`, `-O1`, PCH, `-j 14` | 28.9 s (3 files) | 6.5 s (1 file) |
| `--split-bindings 50` | 15.8 s (4 files) | not measured (one type, no split) |
| `--split-bindings 30` | 13.1 s (5 files) | not measured (one type, no split) |
| `--split-bindings 0` | 41.8 s (1 file) | 6.5 s (1 file) |
| `--split-by-hierarchy` | 14.1 s (14 files) | 6.3 s (2 files) |
| `--split-by-hierarchy`, `-DPEAKRDL_PYBIND_PCH=OFF` | 13.8 s (14 files) | not measured |
| `-DPEAKRDL_PYBIND_O3=ON` | 32.2 s | 12.2 s |
| `-DPEAKRDL_PYBIND_PCH=OFF` | 27.7 s | 6.3 s |
| Default at `-j 1` | 43.8 s | 6.6 s |

- Splitting helps only when a map has many register types. The flat design has one register type, so its build is one main bindings file holding the parent classes, which no split mode divides.
- The default split of 117 types gives files of 100 and 17 types, so the larger file sets the wall time. Even splits were fastest for the MCU: `--split-bindings 30` (files of 30, 30, 30 and 27 types) took 13.1 s, 3.2x faster than one file, at 51.6 s CPU and 1.5 GB peak compiler RSS. `--split-by-hierarchy` took 14.1 s but 75.8 s CPU; one bindings file peaked at 3.8 GB and the default split at 2.8 GB.
- `-O3` added 11% (MCU) and 87% (flat) to the build; the `.so` grew by 0.5% and 12%.
- Disabling the precompiled header made no measurable difference in either design, with the default split or with `--split-by-hierarchy`.

## Recommendations

1. **Very large maps:** use the data backend (`--backend data`, or `auto`); it needs no compiler.
2. **Native maps with many distinct register types:** split them into files of similar size (`--split-bindings 30` gave the shortest MCU build here; `--split-by-hierarchy` was close) and build in parallel.
3. **Optimization level:** keep the `-O1` default unless you have measured a runtime benefit from `-O3`; it cost 11-87% more build time here.

## Technical Details

### Hierarchical Split File Structure

With `--split-by-hierarchy`, register types are grouped by the addrmap or regfile that contains their first instance.

**Main file** (`soc_bindings.cpp`):
- Module initialization (`PYBIND11_MODULE`)
- Base class bindings (`Master`, `MockMaster`, `CallbackMaster`, `MmapMaster`, `CapsuleMaster`, `RegisterBase`, `FieldBase`, `NodeBase`, transactions)
- Forward declarations of, and calls to, each chunk function
- Regfile and addrmap classes and the top-level SoC

**Chunk files** (`soc_bindings_N.cpp`):
- Function `bind_registers_chunk_N(py::module& m)`
- Register-type and field bindings for one addrmap/regfile group
- Independent compilation unit

Example: a design with 3 regfiles (UART, GPIO, Timer), each with its own register types, produces:
- `soc_bindings_0.cpp` - UART register types
- `soc_bindings_1.cpp` - GPIO register types
- `soc_bindings_2.cpp` - Timer register types

### Register-Type Count Split File Structure

With `--split-bindings N`, register types are grouped by count. The main file is the same as above; each chunk file holds the bindings for up to N structural register types.

## Backward Compatibility

- The default splits when an export has more than 100 structural register types; `split_bindings=0` keeps a single bindings file.
- Existing code using the Python API continues to work.
- The generated Python interface does not depend on the split mode or the optimization flags.
