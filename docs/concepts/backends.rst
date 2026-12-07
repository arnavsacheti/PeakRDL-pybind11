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
     - ``registers.npz`` (numpy type/edge tables), a few KB to ~100 KB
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
     - ~1 µs through the C++ descriptor classes
     - ~0.9 µs read / ~0.4 µs write through cached proxies
   * - Best for
     - Day-to-day driving of one IP or a mid-size SoC from a REPL
     - Very large chips (100k to 1M+ register instances), CI signoff runs,
       lab machines without a toolchain

Measured scaling
----------------

Numbers from ``benchmarks/scaling.py`` on an Apple M-series machine (4 fields
per register, 64 registers per block); committed baselines live in
``benchmarks/baselines/``. CI gates on same-run ratios (latency and
size/import flat as instance count grows), not on these absolute values.

.. list-table::
   :header-rows: 1
   :widths: 40 30 30

   * - Case
     - Native
     - Data
   * - 1,024 registers in 16 identical blocks
     - 1.0 MB ``.so``, ~7 s build
     - 1.6 KB database
   * - Same, before per-type class sharing (v0.8.x)
     - 52 MB ``.so``, 100-245 s build, ~3.7 GB compiler RSS
     - n/a
   * - 16,384 registers, one array of 256 blocks
     - 0.47 MB ``.so``, ~4 s build, ~50 MB RSS, ``create()`` < 1 ms
     - 1.5 KB database
   * - 1,048,576 registers (arrayed or replicated)
     - ``.so`` does not grow with instance count (0.47 MB arrayed, 1.3 MB
       replicated at 16,384; 1M arrayed is built and gated in CI)
     - import ~0.06 s, ``create()`` ~15 µs, ~45 MB RSS
   * - 1,048,576 registers, flat (every block separate)
     - not practical (generated source grows with instance count)
     - 106 KB database, ~16 s export
   * - Per-access read / write
     - ~0.9 / ~0.6 µs
     - ~0.9 / ~0.4 µs

SystemRDL's own elaboration dominates the one-time export of a 1M flat
register map (roughly 7 GB of RAM and 30 s before export starts); loading the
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
