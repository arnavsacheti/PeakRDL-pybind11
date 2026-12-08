Choosing a backend
==================

``peakrdl pybind11`` can emit two kinds of output for the same register map.
``--backend auto`` (the default) picks one from the design alone.

.. list-table::
   :header-rows: 1
   :widths: 22 39 39

   * -
     - ``native`` (generated C++ module)
     - ``data`` (build-free database)
   * - Output
     - CMake project; one pybind11 module per chip
     - ``registers.npz`` (numpy type/edge tables), 1.7 KB to 107 KB in the
       benchmark shapes below
   * - Needs a compiler
     - Yes, per chip
     - No; ``load("out_dir", master=...)``
   * - Cost grows with
     - distinct register *paths* (one class per structural register type,
       but parent classes and metadata still follow instance paths)
     - distinct node *types*; array elements and repeated blocks are
       base + stride records, not objects
   * - Typed ``.pyi`` stubs, rich runtime (interrupts, widgets, aliases)
     - Yes
     - No: registers, fields, memory windows, ``walk``/``find``,
       ``read_many``/``write_many``, NumPy snapshots
   * - Per-access overhead
     - ~0.87-0.90 µs read / ~0.56 µs write through the C++ descriptor classes
     - ~0.73-0.94 µs read / ~0.23-0.42 µs write through cached proxies
   * - Best for
     - Day-to-day driving of one IP or a mid-size SoC from a REPL
     - Very large chips (100k to 1M+ register instances), CI signoff runs,
       lab machines without a toolchain

Measured scaling
----------------

Numbers from ``benchmarks/scaling.py`` (4 fields per register, 64 registers
per block) on an Apple M3 Max (14 cores, macOS 27, CPython 3.13.2, Apple clang
21), measured at main 53df797 with #149 and #150 merged. Each value is the
median of three runs; the committed baselines in ``benchmarks/baselines/``
hold those medians. CI gates on same-run ratios (latency, ``.so`` and
database size, and import time flat as instance count grows), not on these
absolute values.

.. list-table::
   :header-rows: 1
   :widths: 40 30 30

   * - Case
     - Native
     - Data
   * - 1,024 registers in 16 identical blocks
     - 1.0 MB ``.so``, ~6.3 s build, ~0.8 GB compiler RSS
     - 1.8 KB database
   * - Same, before per-type class sharing (4415133, v0.8.5 + #141; not
       re-measured)
     - 52 MB ``.so``, 100-245 s build, ~3.7 GB compiler RSS
     - n/a
   * - 16,384 registers, one array of 256 blocks
     - 0.47 MB ``.so``, ~3.8 s build, ``create()`` < 1 ms
     - 1.7 KB database
   * - 1,048,576 registers, one array
     - 0.47 MB ``.so``, ~3.7 s build, ``create()`` ~31 ms, ~351 MB RSS
     - 1.7 KB database, import ~0.1 s, ``create()`` ~14 µs, ~53 MB RSS
   * - 1,048,576 registers, 16 block types replicated
     - 1.3 MB ``.so``, ~9.0 s build, ``create()`` ~31 ms, ~353 MB RSS
     - 1.8 KB database, import ~0.1 s, ``create()`` ~13 µs, ~53 MB RSS
   * - 1,048,576 registers, flat (every block a separate instance)
     - not practical: generated source grows with instance count (8.4 MB at
       1,024 registers, 134 MB at 16,384)
     - 107 KB database, ~7.6 s export, import ~0.1 s, ~55 MB RSS
   * - Per-access read / write
     - ~0.87-0.90 / ~0.56-0.57 µs
     - ~0.73-0.94 / ~0.23-0.42 µs (slowest for arrayed paths)

The pre-sharing row comes from the M-series baseline committed before #143
(2d847e7: 102 s for that build); #143 reported 100-245 s across its runs.

SystemRDL's own compile and elaboration dominate the one-time export of a 1M
flat register map: about 35 s, against ~7.6 s for building the database. The
export process peaks at about 7.3 GB RSS; elaboration alone reached 4.0-7.2 GB
across the three runs, depending on garbage-collection timing. Loading the
exported database afterwards does not need the RDL compiler.

How ``auto`` decides
--------------------

Selection depends only on the elaborated design, never on the host's
``PATH`` or toolchain, and the choice is printed to stderr:

* ``data`` when the number of distinct register paths exceeds
  ``--auto-threshold`` (default 5,000). Array elements and memory words are
  not counted, because native code emits them once.
* ``native`` otherwise.

Pass ``--backend native`` or ``--backend data`` to override. The Python
``Pybind11Exporter`` API always generates native modules. Native output
profiles (``--output-profile``) are ignored for ``data``.

Using the data backend
----------------------

.. code-block:: python

   from peakrdl_pybind11.datadriven import load
   from peakrdl_pybind11.masters import OpenOCDMaster

   soc = load("out_dir", master=OpenOCDMaster())
   soc.blk[3].r10.modify(enable=1)        # policy-checked read-modify-write
   values = soc.snapshot()                # batched reads, address order
   soc.ram[0:4096]                        # memory window slice (NumPy array)
   soc.find(0x4000_1004)                  # containing register or memory

Access policy (RO/RW/WO, write-once, read-clear/set, ...) is enforced from
the database. Implicit read-modify-write on a register with hazardous side
effects raises instead of clobbering special-write fields or triggering a
destructive read. ``snapshot()`` never dumps memory contents unless
``include_mem=True``.

A read-modify-write puts the same value on the bus as the native backend
(:ref:`rmw-payload`). The read is skipped when every bit is either named or
has a write side effect. When the only bits left to carry over are read-only
or undescribed and the register cannot be read safely (no readable field, or
a read side effect), the write goes out without a read and those bits are
written as zero.

Native masters (recording, replay, simulation, caching, observers) from the
optional prebuilt extension work with both backends; see
:doc:`native_middleware`. Reset-value and access-policy signoff runs against
the same database; see :doc:`signoff`.

Known limits
------------

* No hierarchy-array slicing, ``.pyi`` stubs or the interactive runtime
  extras on the data backend.
* Native output for arrays of ``mem`` instances does not export yet; the data
  backend handles them.
* Transport latency (JTAG, SSH) is not measured in CI; only round-trip counts
  with fake transports are.
