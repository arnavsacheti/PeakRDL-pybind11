# PeakRDL-pybind11

[![License](https://img.shields.io/badge/license-GPL--3.0-blue)](https://github.com/arnavsacheti/PeakRDL-pybind11/blob/main/LICENSE)
[![Documentation Status](https://readthedocs.org/projects/peakrdl-pybind11/badge/?version=latest)](https://peakrdl-pybind11.readthedocs.io/en/latest/?badge=latest)

PeakRDL-pybind11 generates Python bindings from SystemRDL register descriptions so a Python-fluent person — bring-up engineer, test author, FW dev, lab automator, debugger — can drive a chip from a REPL or a Jupyter notebook with `dir(soc)` and a docstring as the only documentation needed.

> **Status:** the API in this README follows the design in [`docs/IDEAL_API_SKETCH.md`](docs/IDEAL_API_SKETCH.md), and most of it ships today: [`docs/feature_matrix.rst`](docs/feature_matrix.rst) tracks what is implemented. Every Python example below runs in CI against a freshly generated module ([`tests/test_readme_examples.py`](tests/test_readme_examples.py)). Examples that need unreleased work are labelled **design target** and link the tracking issue. Please file an issue if you hit a gap.

## Quick start

```bash
pip install "peakrdl-pybind11[cli]"
peakrdl pybind11 chip.rdl -o out --soc-name MyChip      # RDL -> C++ bindings + Python package
cd out && pip install .                                  # compile it once
```

```python
import MyChip
from peakrdl_pybind11.masters import MockMaster

soc = MyChip.create()
soc.attach_master(MockMaster())  # swap in OpenOCDMaster / SSHMaster / your own
soc.uart.control.modify(enable=1)  # 1 read + 1 write
print(soc.uart.status.read())
```

Very large maps (thousands of distinct register paths) need no compile step: `peakrdl pybind11 chip.rdl -o out --backend data`
writes a compact `registers.npz`, loaded with `peakrdl_pybind11.datadriven.load("out", master=...)`. `--backend auto`
(the default) picks between the two; see [Usage](docs/usage.rst) for the trade-offs.

Everything below the quick start is optional: the rest of this README tours the runtime extras layered on top of
that core (interrupts, snapshots, widgets, tracing, ...). New contributors should start with the
[architecture overview](CONTRIBUTING.md#architecture).

## Mental model

A generated module is a **typed tree of nodes** that mirrors the RDL hierarchy. Every node knows its path, its absolute address, its kind (`AddrMap`, `RegFile`, `Reg`, `Field`, `Mem`, `InterruptGroup`, `Alias`, `Signal`), its metadata, and which master serves its address range.

```
SoC
├── AddrMap          (peripherals)
│   ├── RegFile      (uart[0..3])
│   │   ├── Reg      (control)
│   │   │   └── Field (enable, baudrate, parity)
│   │   ├── Reg      (status)            ← side-effecting reads (rclr) are flagged
│   │   └── InterruptGroup               ← auto-detected from intr_state/enable/test
│   └── Mem          (sram)              ← buffer-protocol, ndarray, slice
└── Master           (the bus, pluggable)
```

Nodes are *descriptors*, not values. They produce values by reading. Values produced by reads are typed wrappers (`RegisterValue`, `FieldValue`) that behave like ints, decode enums, and round-trip cleanly back into writes.

There are exactly **four primitive operations**:

```python
reg = soc.uart.control
reg.read()  # → RegisterValue   (1 bus read)
reg.write(0x5)  # raw write         (1 bus write, no read)
reg.modify(enable=1)  # RMW               (1 read + 1 write)
reg.poke(0x5)  # explicit "I know what I'm doing", same as .write()
```

`field.read()` reads the parent register and slices. `field.write(v)` is shorthand for `reg.modify(field=v)` — one read, one write. The names are chosen so the bus cost is the obvious reading. Only the named fields change: untouched fields with a write side effect (W1C and friends) get their no-op value, and every other bit, including bits no field describes, is written back as read — the same value on both backends. Inside a native `with reg:` block untouched bits are all written back as read, so a pending W1C flag is cleared on exit ([details](docs/concepts/values_and_io.rst)).

For non-clearing inspection of registers with read-side effects, use `peek()`. Side-effect-only operations are first-class: `clear()`, `set()`, `pulse()`, `acknowledge()`.

## Features

- **Two backends, chosen for you** — `native` (generated C++ module, typed stubs, richest runtime) and `data` (build-free `registers.npz` database, flat cost from 1k to 1M registers: ~52-55 MB RSS, ~0.1 s import, ~0.73-0.94 µs read / ~0.23-0.42 µs write on an Apple M3 Max). `--backend auto` (default) picks by design size. See [choosing a backend](docs/concepts/backends.rst).
- **Derived signoff suites** — reset-value and access-policy checks generated from the RDL, power/security-domain and skip annotations, hardware-safe ordering, and JSON/JUnit evidence that accounts for every register and field exactly once. See [signoff](docs/concepts/signoff.rst).
- **Hierarchy & discovery** — typed tree mirroring RDL. Navigate by attribute or by array index. `soc.find(0x4000_1004)`, `soc.walk(kind="reg")`, `soc.find_by_name("control")` (case-insensitive substring match).
- **Atomic multi-field updates** — `modify(**fields)` is the canonical RMW; kwargs map to fields by name, and an unknown name raises `AttributeError` with a did-you-mean suggestion.
- **Interrupts as a first-class group** — `INTR_STATE`/`INTR_ENABLE`/`INTR_TEST` trios are auto-detected and exposed as `InterruptGroup` nodes with `wait()`, `clear()`, `pending()`, `enable()`, ISR-friendly iteration, and an asyncio variant.
- **Memory with NumPy** — `mem[i]` reads and writes one word; on native modules `mem[10:20]` is a live `MemView` (`.copy()` / `.read()` one-burst snapshots, one-burst slice assignment), with `np.asarray(mem)`, `read_into` / `window`, arrays of memories and `AccessError` for `sw = r` / `sw = w` violations. Data-backend memory windows take the same indices and slice assignment; their slices are NumPy copies.
- **Snapshots & diff** — `soc.snapshot()` for whole-SoC golden-state captures, JSON/pickle round-trip, `snap2.diff(snap1)` for change tables, `soc.restore(snap)` for replay.
- **Jupyter widgets** — `_repr_html_` on every node renders a field table with side-effect badges, color-coded access modes, and click-to-expand source location. `node.watch(period=0.1)` produces a refreshing live monitor.
- **Pluggable masters with tracing & replay** — Mock, OpenOCD, SSH, simulator, and a `RecordingMaster`/`ReplayMaster` pair. Transactions are reified objects you can script.
- **Type-safe stubs** — generated `.pyi` declares the `encode` enum types, field-name literals, and `Unpack[TypedDict]` keyword arguments for `write_fields(...)`, so IDE completion and mypy/pyright catch unknown field names there; value ranges are recorded as `Annotated[int, Range(...)]`.
- **Typed values** — `RegisterValue`/`FieldValue` are immutable, hashable, picklable, JSON-serializable. Mutation goes through `.replace(**fields)` and never through assignment.
- **Side effects loud, not silent** — `repr` shows `⚠ rclr`, `↻ singlepulse`, `✱ sticky`, `⚡ volatile`. `with soc.no_side_effects():` blocks destructive reads. `--strict-fields=false` opt-out exists for C-driver porting and emits a `DeprecationWarning` on every loose assignment.

## Quick example

Three vignettes adapted from [`docs/IDEAL_API_SKETCH.md`](docs/IDEAL_API_SKETCH.md) §24 and written against today's API. They assume `chip.rdl` has a `uart` regfile with `control` (`enable`, `loopback`, and `baudrate`/`parity` fields with RDL `encode` enums), `status`, `data` and `intr_state`/`intr_enable`/`intr_test` registers, plus a `ram` memory.

### Bring-up

```python
import MyChip
from MyChip import chip__uart__control__baudrate_e as BaudRate
from peakrdl_pybind11.masters import OpenOCDMaster

soc = MyChip.create()
soc.attach_master(OpenOCDMaster())
print(soc.uart.control.read())
soc.uart.control.modify(enable=1, baudrate=BaudRate.BAUD_115200)
soc.uart.data.write(ord("A"))
soc.uart.status.tx_ready.wait_for(True, timeout=1.0)
```

A field's RDL `encode` enum is generated as `<register path>__<field>_e`, so `chip.uart.control.baudrate` gets `chip__uart__control__baudrate_e`. `field.read()` decodes to it and `field.choices` lists its members.

### Test

```python
from MyChip import chip__uart__control__baudrate_e as BaudRate


def test_uart_loopback(soc):
    soc.uart.control.modify(enable=1, loopback=1, baudrate=BaudRate.BAUD_115200)
    soc.uart.data.write(0xA5)
    soc.uart.status.rx_ready.wait_for(True, timeout=0.1)
    assert soc.uart.data.read() == 0xA5
```

### Interrupts

Interrupt trios are detected at export time and bound as `soc.uart.interrupts` (also `soc.interrupts.uart`):

```python
soc.uart.interrupts.tx_done.wait(timeout=1.0)
soc.uart.interrupts.tx_done.clear()
soc.uart.interrupts.clear_all()
```

### Bulk memory init

Both backends run this snippet; on native modules `soc.ram[0:1024]` is a live `MemView` that NumPy reads in one burst, and on the build-free data backend (`peakrdl pybind11 chip.rdl -o out_data --backend data`) it is a NumPy copy.

```python
import numpy as np
from peakrdl_pybind11.datadriven import load
from peakrdl_pybind11.masters import MockMaster

soc = load("out_data", master=MockMaster())
soc.ram[:] = 0
soc.ram[0:64] = np.arange(64, dtype=np.uint32) * 4
checksum = np.bitwise_xor.reduce(soc.ram[0:1024])
```

## Installation

```bash
pip install peakrdl-pybind11
```

## Usage

### Command line

```bash
peakrdl pybind11 input.rdl -o output_dir --soc-name MySoC --top top_addrmap --gen-pyi
```

RDL that uses the exporter's UDPs (`is_flag`, `is_enum`, `flag_disable`, `flag_names`) must also pass the shipped declarations first, e.g. `peakrdl pybind11 "$(python -c 'import peakrdl_pybind11 as p; print(p.UDP_RDL_PATH)')" input.rdl -o output_dir`.

#### CLI options

- `--backend auto|native|data` — default: `auto`. Uses the build-free data backend when distinct register paths exceed 5,000 (array elements are not counted: native code emits them once), including designs with memory windows. Otherwise generates native C++ bindings. The data backend supports memory index/slice I/O and NumPy-style array views but not the richer generated runtime. The choice depends only on the design, never on the host's `PATH`, and is printed to stderr. Explicit `native`/`data` bypass selection; the Python `Pybind11Exporter` API remains native.
- `--auto-threshold COUNT` — configure the register-path cutoff for `auto`; `0` selects data for any map with registers. Counting does not expand arrays or memory words.
- `--soc-name` — name of the generated SoC module (default: derived from input file)
- `--top` — top-level address map node to export (default: top-level node)
- `--output-profile full|compact|minimal` — native output selection. `full` preserves stubs, schema, alias/interrupt metadata and root mirrors; `compact` omits schema/root mirrors; `minimal` omits all optional artifacts. CLI flags override `[pybind11]` settings in `peakrdl.toml`.
- `--gen-pyi` / `--no-gen-pyi`, `--gen-schema` / `--no-gen-schema`, `--gen-interrupts` / `--no-gen-interrupts`, `--gen-aliases` / `--no-gen-aliases`, `--root-mirror` / `--no-root-mirror` — override individual native profile defaults.
- `--split-bindings COUNT` — split bindings into multiple files when the number of distinct structural register types exceeds COUNT. Default: 100. Set to 0 to disable. Ignored when `--split-by-hierarchy` is used.
- `--split-by-hierarchy` — group each register type with its first addrmap/regfile instance for parallel compilation.

For large register maps, compilation can be slow. PeakRDL-pybind11 emits one C++ class per structural register type and a CMake project that compiles split binding files in parallel, at `-O1` and without LTO by default — see [`COMPILATION_OPTIMIZATIONS.md`](COMPILATION_OPTIMIZATIONS.md) for the measured effect of each option.

Native output profiles and their artifact overrides are ignored when explicit or automatic backend selection chooses `data`; that backend emits `registers.npz` plus a typed loader, which `--no-gen-pyi` skips.

The data backend needs no per-chip compile: `peakrdl pybind11 chip.rdl -o out_data --backend data` writes
`out_data/registers.npz`, which loads directly:

```python
from peakrdl_pybind11.datadriven import load
from peakrdl_pybind11.masters import OpenOCDMaster

soc = load("out_data", master=OpenOCDMaster())
values = soc.snapshot()  # policy-checked batched reads, in address order
```

The same export writes `out_data/chip.py` and its `chip.pyi` stub: with `out_data` on the import path, `chip.load(master=...)` returns the same proxies, typed down to every register, field, memory, array and `modify(...)` keyword (see [typed access](docs/concepts/backends.rst#typed-access)).

Data-backend memory windows support `soc.ram[i]`, NumPy slices such as
`soc.ram[0:4096]`, scalar/vector slice assignment, and `ram.read(start, count)` /
`ram.write(values, start)`. Transfers use bounded `read_many`/`write_many` batches;
word geometry and software read/write permissions come from the database.
`soc.walk()` includes memory windows without reading their contents, and
`soc.find(address)` returns the containing register or memory window.
`soc.snapshot()` never dumps untyped memory contents unless `include_mem=True`
is requested; declared registers inside a memory remain included.
Signoff reports account for each memory window as explicitly unchecked, with a
reason; they do not claim a full-memory reset or data-pattern test was performed.

OpenOCD batches use one Tcl RPC with contiguous bursts; SSH batches stream one
remote shell script per batch (`devmem` still runs once per register).
Callback masters accept batch callbacks to avoid per-register dispatch.
Transport semantics and round-trip counts are tested with fake transports;
hardware latency/throughput verification is outside CI.

### Native middleware (opt in)

The optional **prebuilt package extension** provides recording, replay,
side-effect simulation, caching and observers for both backends without adding
their implementations to per-chip builds:

```python
from peakrdl_pybind11.masters import (
    NativeMockMaster,
    NativeSimMaster,
    NativeCachingLayer,
    NativeRecordingMaster,
    native_available,
)

cache = NativeCachingLayer(NativeSimMaster(NativeMockMaster()))
recording = NativeRecordingMaster(cache)
soc.attach_master(recording)  # compiles metadata once, not on accesses
cache.cache_for(soc.uart.control, 0.05)
```

`native_available()` reports whether the optional extension was built. These
opt-in names have Python fallbacks; existing `RecordingMaster`/`SimMaster` imports
remain unchanged. Wheels for CPython 3.10–3.14 on Linux (manylinux/musllinux,
x86_64/aarch64), macOS (arm64/x86_64) and Windows (AMD64, ARM64 for 3.11+) ship the extension
prebuilt; source installs without a compiler still work, or set
`PEAKRDL_PYBIND11_NO_NATIVE=1` to omit the extension. Native virtual calls do not
honor Python subclass overrides, and `.events` materializes a detached list.
See [native middleware](docs/concepts/native_middleware.rst) for the stable capsule
ABI, cache/observer contracts, build trade-offs and measured backend comparisons.


### Signoff

Reset-value and software-access-policy checks are derived from the same database the data backend uses; no per-register tests and no C++ build:

```bash
# Self-test the suite against the policy-aware simulator
python -m peakrdl_pybind11.signoff --rdl chip.rdl -o evidence

# Against hardware: explicit master factory, reads first, writes/destructive reads opt-in
python -m peakrdl_pybind11.signoff --db out_dir --hardware \
    --master lab.transport:connect --no-side-effects -o observations
```

`evidence/signoff.json` and `signoff.xml` (JUnit) hold one final record per register and field (`passed`, `failed`, `skipped`, or `unchecked`, each with a reason), tied to the RDL path, absolute address, source hashes and revision. The run fails if `passed + failed + skipped + unchecked` does not equal the database totals. Against the simulator, the checks for 1,048,576 registers (4,194,304 fields) take about 0.29 s and 228 MiB peak RSS on an Apple M3 Max; a CLI run from a saved database, writing 1.1 GB of JSON and 1.2 GB of JUnit XML evidence, takes about 2.6 s. `--evidence-detail failures` (or `summary`) lists only non-passed (or failed) registers in full and folds the rest into per-array index ranges that still account for every instance; `--compress` gzips both reports. The simulator checks the suite and transport, not silicon; unobservable or unsafe-to-probe fields are reported `unchecked`, never silently passed. Full options, domain/skip UDPs and hardware-safety rules are in [signoff](docs/concepts/signoff.rst).

### Python API

```python
from peakrdl_pybind11 import Pybind11Exporter
from systemrdl import RDLCompiler

# Compile SystemRDL
rdl = RDLCompiler()
rdl.compile_file("chip.rdl")
root = rdl.elaborate()

# Export to PyBind11, then `cd out && pip install .` as in the quick start
exporter = Pybind11Exporter()
exporter.export(root, "out", soc_name="MyChip")

# For large designs, enable hierarchical binding splitting (recommended)
exporter.export(root, "out", soc_name="MyChip", split_by_hierarchy=True)
```

### Using generated modules

```python
import MyChip
from MyChip import chip__uart__control__baudrate_e as BaudRate
from MyChip import chip__uart__control__parity_e as Parity
from peakrdl_pybind11.masters import MockMaster

soc = MyChip.create()
soc.attach_master(MockMaster())

# Read a register — typed value with decoded fields in repr
v = soc.uart.control.read()
print(v)

# Atomic multi-field update — one read, one write
soc.uart.control.modify(enable=1, baudrate=BaudRate.BAUD_115200, parity=Parity.NONE)

# Stage several field writes: one read on entry, one write on exit
with soc.uart.control as r:
    r.enable.write(1)
    r.baudrate.write(BaudRate.BAUD_115200)
    if r.parity.read() == Parity.NONE:  # served from the staged value
        r.parity.write(Parity.EVEN)

# Snapshot & diff
snap1 = soc.snapshot()
soc.uart.data.write(0x42)
snap2 = soc.snapshot()
print(snap2.diff(snap1))
```

`modify(**fields)` is the canonical multi-field update. The `with soc.uart.control as r:` block is the secondary form, for staging several field writes around an intermediate read. Staging by attribute assignment (`r.enable = 1`) is a **design target** ([#157](https://github.com/arnavsacheti/PeakRDL-pybind11/issues/157)); today it raises `AttributeError`, so write through the field (`r.enable.write(1)`).

## Requirements

- Python >= 3.10
- [systemrdl-compiler](https://pypi.org/project/systemrdl-compiler/) >= 1.30.1
- [NumPy](https://numpy.org/) — hard runtime dependency (bursts, bulk reads, buffer protocol, snapshot frames)
- [Jinja2](https://palletsprojects.com/p/jinja/)
- CMake >= 3.15 (for building generated modules)
- C++11 compatible compiler (for building generated modules)
- [pybind11](https://pybind11.readthedocs.io/) (runtime dependency for generated code)

## Benchmarks

Performance benchmarks measure export and build times across realistic register maps:

```bash
# Run fast export benchmarks
python benchmarks/run_benchmarks.py fast

# Run all benchmarks
pytest benchmarks/ --benchmark-only

# See all benchmark options
python benchmarks/run_benchmarks.py
```

See [benchmarks/README.md](benchmarks/README.md) for detailed documentation.

## Documentation

Full documentation is available at [ReadTheDocs](https://peakrdl-pybind11.readthedocs.io/). The full design sketch lives in [`docs/IDEAL_API_SKETCH.md`](docs/IDEAL_API_SKETCH.md).

To build the documentation locally:

```bash
pip install -e .[docs]
cd docs
make html
```

The built documentation will be in `docs/_build/html/`.

## License

This project is licensed under the GPL-3.0 License — see the [LICENSE](LICENSE) file for details.
