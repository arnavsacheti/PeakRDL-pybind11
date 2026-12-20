Performance evolution
=====================

Performance is one of the design inputs, alongside API coverage, generated-code
readability, package portability, and runtime ergonomics.  These plots track
those trade-offs across representative release milestones using the same
three-register SystemRDL input at every point.  The input file is unchanged
across all measured tags, so movement comes from the generator and runtime—not
from a changing register map.

.. note::
   v0.2.0 is the first comparable point: v0.1.0 does not produce a
   buildable reference package under the shared toolchain, so it is omitted
   instead of mixing missing build and runtime values into the plots.

Pipeline cost
-------------

.. figure:: _static/benchmarks/release-pipeline.svg
   :alt: Four line charts showing generation time, wheel build time, generation peak memory, and build peak memory from v0.2.0 through v0.10.0.
   :width: 100%

   End-to-end generation and clean wheel-build cost for each release milestone.

The generated surface grew substantially while clean build time stayed
between 4.3 and 5.0 seconds on the reference machine.  From v0.2.0 to v0.9.3,
generation rose from 22 ms to 84 ms; v0.10.0 then cut it to 58 ms.  Build peak
RSS rose from 345 MiB at v0.2.0 to 513 MiB at v0.8.5, settled near 500 MiB
through v0.9.3, and reached 531 MiB at v0.10.0.  Generation peak RSS moved much
less, staying between 43 MiB and 50 MiB.  For this series, compiler
memory—not generation memory—accounts for the meaningful capacity change.  The
intentionally small input isolates per-release overhead; it is not a
register-count scaling study.

Runtime and artifact cost
-------------------------

.. figure:: _static/benchmarks/release-runtime-size.svg
   :alt: Two line charts showing register read and write latency and generated source and wheel size from v0.2.0 through v0.10.0.
   :width: 100%

   Direct register-access latency and generated artifact size for the same input.

The v0.4 read spike records an instructive intermediate design: that release
rebuilt field metadata by inspecting the generated object on every read.  v0.5
moved the layout to generated lookup tables, cutting the measured read from
6.4 microseconds to 1.6 microseconds.  Later releases add richer values,
batching, runtime services, and the broader target API; by v0.10.0, reads take
2.31 microseconds and writes take 1.52 microseconds.  The generated sources are
139 KiB (about 5.6× v0.2.0), while the compiled wheel is 153 KiB (about 1.6×).
Between v0.8.5 and v0.8.8, source output grows by just 0.87 KiB and the wheel by
0.25 KiB, with read/write latency effectively unchanged.  v0.9.0 adds 7.1 KiB of
source and 6.2 KiB of wheel, and its read and write latency stays within
run-to-run noise of v0.8.8's (2.28 versus 2.26 microseconds for reads, 1.49
versus 1.57 for writes).  v0.9.3 adds 1.6 KiB of source and 0.1 KiB of wheel
with unchanged latency; v0.10.0 adds 6.5 KiB of source and 8.1 KiB of wheel,
again with latency unchanged (2.31 microseconds reads, 1.52 writes).

100k+ scale envelope
--------------------

Release comparisons isolate fixed overhead with a tiny input.  This separate
sweep measures 1,000 registers / 5,000 fields through 100,001 registers /
500,005 fields.  Every instance has a distinct path and contiguous 32-bit
address slot, but all instances share one structural register type containing
five fields.  Regfiles group 256 instances; structural deduplication emits the
register binding only in the group containing its first instance.

.. figure:: _static/benchmarks/scale-envelope.svg
   :alt: Three line charts showing compile and export time, generation peak memory, and generated source size from one thousand through more than one hundred thousand registers.
   :width: 100%

   Current-exporter scaling over the entire contiguous synthetic address region.

The upper point validates every node and every address from ``0x0`` through
``0x61a80`` before recording a result.  Compile and elaboration take 13.611
seconds, export takes 12.843 seconds, and full-region validation takes 0.618
seconds.  The export emits one register binding chunk and 1,024,729,558 bytes
of source, including 27,283,603 bytes of C++.  The worker peaks at
3,609.047 MiB RSS; the same 100,001-register shape peaked at 3,607.094 MiB and
3,608.016 MiB in the field-profile and output-profile sweeps of the same
session.  Parent classes and per-path metadata still grow with instance
count; register and field class definitions are shared.

A clean 1,000-register / 5,000-field control wheel build takes 7.600 seconds,
peaks at 597.875 MiB RSS, and produces a 355,662-byte wheel from 10,371,495
bytes of source, including 336,900 bytes of C++.  Shared native base methods
and structural register types both contribute to the compact generated C++.
These observations use the current toolchain below, not the historical
release-history toolchain.

No 100k-register wheel build or native runtime sweep was performed.  Wheel
building remains opt-in through ``--build-max-registers``; generated-source
size is not a substitute for an observed wheel size, build time, or runtime
latency.  Much of the full-profile footprint is offline schema data, which
the compact profile can omit without changing the C++ inputs.

Uneven field-distribution envelope
----------------------------------

Register count alone is not a sufficient description of exporter work.  The
field-profile sweep holds the register counts at 1,000, 10,000, and 100,001
while changing the field layout repeated within every 32-bit register.  Its
six profiles are ``word32``, ``bytes4``, ``mixed-1-8-4``, ``nibbles5``,
``flags8-packed``, and ``flags8-spread``.  The checked-in schema records each
profile's field definitions, field count, total field bits, and layout counts
alongside the timing and output measurements, so the chart can be regenerated
without reconstructing a shape from its short name.

.. figure:: _static/benchmarks/field-profile-comparison.svg
   :alt: Four grouped horizontal bar charts compare total fields, source export time, generation peak resident memory, and generated source size for word32, bytes4, mixed-1-8-4, nibbles5, flags8-packed, and flags8-spread at the largest register count shared by all profiles.
   :width: 100%

   Field-profile comparison at the largest shared register count.  Each panel
   uses the same six profiles, avoiding overlapping multi-series lines.

The first panel is deliberately a field-total panel rather than a normalized
score: it separates the cost of visiting more fields from the cost associated
with a particular bit arrangement.  The other panels compare the measured
source export time, generation peak RSS, and emitted source footprint at the
largest register count all six series share.  The renderer selects that point
from the data rather than assuming that the largest requested size completed
for every future profile.

``flags8-packed`` places eight one-bit flags next to one another; the flags
occupy one compact bit range.  ``flags8-spread`` retains eight one-bit fields
but distributes them across the register bit positions.  This isolates layout
geometry from field cardinality.  The remaining profiles vary the mix and
width of regular fields, making the sweep useful for distinguishing the cost
of a field-rich map from the cost of a sparse-looking bit layout.

At 100,001 registers, ``word32`` contains 100,001 fields and emits
316,312,030 bytes in 4.734 seconds while peaking at 1,705.938 MiB RSS.  The
two eight-flag profiles each contain 800,008 fields.  Packed flags emit
1,568,743,833 bytes in 19.157 seconds and peak at 4,688.578 MiB; spread flags
emit 1,572,743,898 bytes in 18.727 seconds and peak at 5,071.125 MiB.  These
single-run differences do not establish that either bit placement is
intrinsically faster.

The sweep measures generated source before native compilation.  Every
uniform profile shares one register type; the mixed profile shares three.
Each profile emits one register binding chunk, while its validated instance
and field totals remain unchanged.  No 100k wheel or native runtime result is
reported.  Missing build measurements are not zero-sized or successful
builds.

The field-profile names are benchmark fixtures only.  They describe generated
SystemRDL inputs and are not exporter CLI choices.  Output artifact selection
uses the controls below; it never changes the fields in the input design.

Generated-output profiles
-------------------------

``--output-profile full|compact|minimal`` selects a base artifact set.
``full`` preserves the historical output: stubs, schema, interrupt and alias
metadata, and legacy root-level mirrors are all enabled.  ``compact`` keeps
``.pyi`` stubs plus alias and interrupt runtime metadata, but disables the
offline schema and root mirrors.  ``minimal`` is an explicit opt-out profile:
it disables all five optional artifact groups and retains the package and
native build inputs required to build and use the generated module.

Every profile default can be overridden symmetrically with
``--gen-pyi`` / ``--no-gen-pyi``, ``--gen-schema`` / ``--no-gen-schema``,
``--gen-interrupts`` / ``--no-gen-interrupts``, and
``--gen-aliases`` / ``--no-gen-aliases``.  Root copies use
``--root-mirror`` / ``--no-root-mirror``.  For example:

.. code-block:: console

   peakrdl pybind11 design.rdl -o build/generated --output-profile compact
   peakrdl pybind11 design.rdl -o build/generated --output-profile compact \
     --gen-schema --no-gen-pyi

PeakRDL's native ``peakrdl.toml`` configuration uses flat keys in the exporter
table.  Explicit CLI switches override these values for one invocation.

.. code-block:: toml

   [pybind11]
   output_profile = "compact"
   gen_pyi = true
   gen_schema = false
   gen_interrupts = true
   gen_aliases = true
   root_mirror = false

.. figure:: _static/benchmarks/output-profile-comparison.svg
   :alt: Four horizontal bar charts compare total generated source, source export time, generation peak resident memory, and a package-text deflate proxy for full, compact, and minimal output profiles at 100,001 registers. The deflate proxy is not a wheel size.
   :width: 100%

   Generated-output cost at the largest register count shared by all profiles.
   The package-text deflate proxy is explicitly not a wheel-size measurement.

.. list-table:: Output-profile results at 100,001 registers
   :header-rows: 1
   :widths: 26 18 28 28

   * - Metric
     - Full
     - Compact
     - Minimal
   * - Total generated source
     - 1,024,733,770 B
     - 35,329,290 B
     - 32,027,846 B
   * - Source export
     - 12.692240 s
     - 4.788263 s
     - 4.179187 s
   * - Generation peak RSS
     - 3,608.016 MiB
     - 1,702.422 MiB
     - 1,697.734 MiB
   * - Package-text deflate proxy
     - 6,384,925 B
     - 970,361 B
     - 693,732 B

The C++ portion is fixed at exactly 27,287,329 bytes in all three profiles;
the additional savings come from optional Python, schema, stub, and mirrored
artifacts.  The compressed package-text value is a deterministic deflate proxy,
not a wheel size.  Peak RSS is the worker-process high-water mark through
export, sampled before manifest inspection, deflate calculation, or an optional
wheel build.  No 100k wheel was built.  These output profiles apply only to the
native backend; explicit or automatic selection of the data backend emits
``registers.npz`` (plus its typed loader unless ``--no-gen-pyi``) and ignores
native output profiles.

Sparse 2 TiB address span
-------------------------

The same 1,000, 10,000, and 100,001-register shapes were also spread evenly
from ``0x0`` through ``0x200_0000_0000`` (2 TiB).  The benchmark checks the
absolute address of every generated register, including the exact upper
endpoint, rather than inferring the span from the first and last nodes.

.. figure:: _static/benchmarks/sparse-address-comparison.svg
   :alt: Three line charts comparing generation time, peak memory, and source size for contiguous layouts and sparse layouts spanning two tebibytes.
   :width: 100%

   Sparse address distance has little effect once register and field counts are held constant.

At the upper point, only 400,004 bytes contain registers within a
2,199,023,255,556-byte inclusive region: an address density of
``1.819e-7``, or about ``0.0000182%``.  Compile and elaboration take 13.833
seconds, full-address validation takes 0.643 seconds, and export takes 12.842
seconds.  The worker peaks at 3,624.250 MiB RSS and emits 1,026,638,809 bytes
of source, including 27,828,366 bytes of C++, in one register binding chunk.
The contiguous export takes 12.843 seconds, peaks at 3,609.047 MiB, and emits
1,024,729,558 bytes, including 27,283,603 bytes of C++.

The similar emitted footprints show that output does not grow in proportion
to address holes.  One-run timing and peak-memory differences are not
performance guarantees.  Generator work follows populated nodes, field
layouts and emitted metadata, rather than numeric address span.  Access paths
use 64-bit addresses, so the 2 TiB endpoint is representable.  This does not
imply that a contiguous 2 TiB ``MmapMaster`` backing is practical or portable,
and no native transaction latency is reported at the 100k point.

Methodology and reproduction
----------------------------

These are directional comparisons, not performance guarantees.  Absolute
times depend on the host, Python, compiler, CMake, pybind11, and system load.
All releases in a graph are collected serially in one run on the same host.

The benchmark code lives in the repository:

* `Release-history collector <https://github.com/arnavsacheti/PeakRDL-pybind11/blob/main/benchmarks/collect_release_metrics.py>`_
* `100k, sparse-region, and field-profile runner <https://github.com/arnavsacheti/PeakRDL-pybind11/blob/main/benchmarks/benchmark_scale_envelope.py>`_
* `Output-profile runner <https://github.com/arnavsacheti/PeakRDL-pybind11/blob/main/benchmarks/benchmark_output_profiles.py>`_
* `Scale correctness and stress tests <https://github.com/arnavsacheti/PeakRDL-pybind11/blob/main/benchmarks/test_scale_envelope.py>`_
* `Checked benchmark results <https://github.com/arnavsacheti/PeakRDL-pybind11/tree/main/benchmarks/results>`_
* `Documentation graph renderer <https://github.com/arnavsacheti/PeakRDL-pybind11/blob/main/benchmarks/render_release_metrics.py>`_

.. list-table:: Measurement definitions
   :header-rows: 1
   :widths: 24 76

   * - Metric
     - Definition
   * - Generation
     - Median of seven clean SystemRDL compile, elaborate, and export runs.
   * - Build
     - One clean Release wheel build through ``python -m build`` and Ninja.
   * - Read / write
     - Median of seven 20,000-operation runs through the same Python-backed master; reported per call.
   * - Source size
     - All files emitted by the exporter before any build files are created.
   * - Wheel size
     - Size of the platform wheel produced by the clean build.
   * - Peak memory
     - Maximum resident set size for the generation worker or build process tree; includes tool and interpreter baselines.
   * - 100k+ sweep
     - One clean worker per size; verifies register count, field count, first address, last address, and contiguous region size before exporting.
   * - Sparse sweep
     - One clean worker per size; verifies every absolute register address over the exact 2 TiB span, occupied bytes, and address density before exporting.
   * - Field-profile sweep
     - One clean worker per profile and size; records the declared repeated field layouts plus total fields, total field bits, source export time, generation peak RSS, source bytes, and binding chunks.  The comparison figure selects the largest register count shared by every profile.
   * - Output-profile sweep
     - One clean worker per output profile and size over the same ``nibbles5`` input; records the effective output booleans, complete manifest, overlapping source categories, export time, and worker peak RSS through export, sampled before output analysis.
   * - Package-text deflate proxy
     - Level-9 deflate size of named text files inside the generated Python package.  It is deterministic comparison data and explicitly not a wheel size.

All series were collected on December 17, 2026 on an Apple M3 Max with
macOS 27.0.1, CPython 3.13.2 and CMake 4.4.4.  The release series was
re-collected in one run from v0.2.0 through v0.10.0 with its historical build
toolchain (pybind11 3.0.4, scikit-build-core 0.10.7, Ninja 1.13.2).  The dense,
sparse, field-profile and output-profile series use pybind11 3.1.0,
scikit-build-core 1.1.2 and Ninja 1.13.2.  Only the 1,000-register dense
control includes a wheel build; the profile matrices are generation-only
measurements even though build tools were installed.

Each envelope payload records its checkout base in ``environment.commit`` and
whether uncommitted source was included in ``environment.git_dirty``.  The
refreshed envelopes were measured on main 8c0e6d5 (after v0.10.0, including the
typed data-backend loader, array views and small-bug fixes) plus the
release-series collector commit (``environment.commit`` 400cec5,
``git_dirty=false``); they are not measurements of an immutable release tag.
Compile and elaboration use systemrdl-compiler 1.32.2 and are markedly slower
here (13.6 seconds at 100,001 registers) than in the December 6 refresh
(7.9 seconds); export time, which this package controls, is unchanged within
noise, so compare compile times only within one refresh.

Recreate the JSON and SVGs with:

.. code-block:: console

   uv run --python 3.13 --group benchmark --with pybind11==3.0.4 \
     --with scikit-build-core==0.10.7 --with ninja \
     python benchmarks/collect_release_metrics.py
   uv run --python 3.13 --group benchmark --with pybind11==3.1.0 \
     --with scikit-build-core==1.1.2 --with ninja==1.13.2 \
     python benchmarks/benchmark_scale_envelope.py --build-max-registers 1000
   uv run python benchmarks/benchmark_scale_envelope.py \
     --sizes 1000 10000 100001 --max-address 0x200_0000_0000 \
     --output benchmarks/results/sparse_scale_envelope.json
   uv run --python 3.13 python benchmarks/benchmark_scale_envelope.py \
     --sizes 1000 10000 100001 \
     --field-profiles word32 bytes4 mixed-1-8-4 nibbles5 flags8-packed flags8-spread \
     --output benchmarks/results/field_profile_envelope.json
   uv run --python 3.13 python benchmarks/benchmark_output_profiles.py \
     --sizes 1000 10000 100001 --profiles full compact minimal \
     --output benchmarks/results/output_profile_envelope.json
   uv run --python 3.13 python benchmarks/render_release_metrics.py

The opt-in pytest stress case recreates the 100,001-register export and its
structural assertions:

.. code-block:: console

   PEAKRDL_RUN_100K_STRESS=1 uv run --group benchmark \
     pytest benchmarks/test_scale_envelope.py -m stress

Raw observations and environment metadata live in
``benchmarks/results/release_history.json`` and
``benchmarks/results/scale_envelope.json``, with the sparse observations in
``benchmarks/results/sparse_scale_envelope.json`` and the uneven-field results
in ``benchmarks/results/field_profile_envelope.json``.  Output-selection
observations live in ``benchmarks/results/output_profile_envelope.json``.  Keep
those files and the generated SVGs in the same change when refreshing the
figures.
