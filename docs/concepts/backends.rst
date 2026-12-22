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
       benchmark shapes below, plus a typed loader (``<soc>.py`` and its
       ``.pyi`` stub)
   * - Needs a compiler
     - Yes, per chip
     - No; ``load("out_dir", master=...)`` or the typed ``<soc>.load(master=...)``
   * - Cost grows with
     - distinct register *paths* (one class per structural register type,
       but parent classes and metadata still follow instance paths)
     - distinct node *types*; array elements and repeated blocks are
       base + stride records, not objects
   * - Typed ``.pyi`` stubs
     - Yes, one class per generated class
     - Yes, one class per structural type (see `Typed access`_)
   * - Rich runtime (interrupts, widgets, aliases)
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
profiles (``--output-profile``) are ignored for ``data``; ``--soc-name``
names its typed loader and ``--no-gen-pyi`` skips it.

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

Array views
~~~~~~~~~~~

Arrays are :class:`~peakrdl_pybind11.datadriven.NodeArray` views with the
native ``ArrayView`` surface (:doc:`arrays`). Indexing follows NumPy:
integers on every axis return the element; slices (negative steps included),
``...`` and partial index tuples return another view. A view keeps one range
per axis, so slicing a million-element array takes constant time and memory
and creates no element objects.

.. code-block:: python

   soc.blk[3]                         # the element (a regfile)
   soc.blk[2:6]                       # view, shape (4,)
   soc.blk[2:6].r10.read()            # ndarray, dtype by regwidth (uint32 here)
   soc.blk.r10.enable.read()          # one field of every element (bool for 1-bit fields)
   soc.blk[::2].r10.write(0)          # broadcast write
   soc.blk.r10[...] = np.arange(len(soc.blk))   # element-wise write
   soc.blk[1:3].r10.modify(enable=1)  # batched read-modify-write
   soc.grid[::-1, 1]                  # 2-D: column 1, last row first
   soc.blk.regs.shape                 # (4, 2, 3) for regs[2][3] inside blk[4]
   list(soc.walk(kind="array"))       # one NodeArray per array instance

Attribute access projects every element onto a member, through regfile and
addrmap arrays down to registers and fields; ``arr["name"]`` reaches members
whose names collide with the view API (``read``, ``shape``, ``path``, ...).
``read()``, ``write()`` (also ``arr[...] = value``) and ``modify()`` compute
the element addresses with NumPy and go through the master's ``read_many`` /
``write_many``, 65,536 accesses per call (``read_many_numpy`` /
``write_many_numpy`` when the master provides them). They apply the scalar
register rules to every element: the access policy, side-effect guards and
read-modify-write payload are checked once for the view before any bus
traffic; a read-modify-write then issues all of its reads before all of its
writes, where the native ``ArrayView`` runs one read-modify-write per element.
Values broadcast to the view's shape, and ``modify()`` takes per-element field
values (``soc.blk[:4].r10.modify(mode=np.arange(4))``). Register writes mask each
value to the register width like ``Register.write``; out-of-range field values
raise ``ValueError``.

Compared with the native ``ArrayView``, register reads use the register's own
width (``uint8`` to ``uint64``, ``object`` above 64 bits) instead of always
``uint64``; ``info.path`` includes the view's selection (``top.blk[2:6]``)
and ``info.entry_type_name`` is empty; arrays nested inside arrayed blocks
work. Both backends report the selected byte strides (negative for reversed
slices) and the address at the normalized slice start, even for empty views.

Typed access
------------

The data export also writes a typed loader beside the database:
``out_dir/<soc>.py`` and its stub ``out_dir/<soc>.pyi``, where ``<soc>`` is
``--soc-name`` (``soc_name=`` for
:func:`~peakrdl_pybind11.datadriven.export_datadriven`) or the root addrmap's
name. ``--no-gen-pyi`` (``gen_pyi=False``, or ``gen_pyi = false`` under
``[pybind11]`` in ``peakrdl.toml``) writes only ``registers.npz`` and removes
a loader that an earlier export wrote there. With ``out_dir`` on the import
path, or on mypy's ``mypy_path`` / pyrefly's ``search-path``:

.. code-block:: python

   import chip                                  # out_dir/chip.py + out_dir/chip.pyi
   from peakrdl_pybind11.masters import OpenOCDMaster

   soc = chip.load(master=OpenOCDMaster())      # loads registers.npz beside chip.py
   reveal_type(soc.blk[3].r10)                  # chip__blk__r0_t, a Register
   soc.blk[3].r10.modify(enable=1, mode=chip.mode_e.FAST)
   soc.blk[3].r10.modify(enabel=1)              # type error: no such writable field
   reveal_type(soc.blk[:].r10.enable.read())    # NDArray[np.bool_]
   reveal_type(soc.ram[0:16])                   # NDArray[np.uint32]

The stub has one class per structural type of the database, shared by every
instance and array element with that layout, plus one per array element type
and rank (``<element>_array<rank>_t``). Classes are named after the first
instance path of their type and subclass the runtime ``Node``, ``Register``,
``Memory`` and ``NodeArray`` proxies, so their whole API is typed too. They
exist only for type checkers: ``chip.load()`` returns the ordinary proxies, so
import the classes under ``typing.TYPE_CHECKING`` to annotate your own code.
``chip.py`` also defines the RDL ``encode`` enums (``chip.mode_e``) at runtime.
The database does not record the register-level ``is_flag``/``is_enum`` UDPs,
so register reads stay typed as ``RegisterValue``.

``modify()`` and ``write_fields()`` take a register's writable fields as
keyword arguments, so a misspelled or read-only field is a type error just as
it is a runtime error. Children named like a Python keyword or a proxy
attribute (``in``, ``read``, ``width``, ...) are typed through
``node["name"]``; a writable field with such a name keeps
``modify(**fields)`` open for that register. Other unknown names fall back to
the dynamic proxies' ``Node | NodeArray``. CI type-checks a generated stub and
sample code with pyrefly.

Stub size follows the number of distinct types and their member lists, not
instances. Loader plus stub for the arrayed, replicated and memrich benchmark
shapes is 8.0 KB, 8.2 KB and 15.7 KB at 1,048,576 registers, generated in
about 17 ms, as at 100,000 registers; ``benchmarks/scaling.py`` gates both
ratios. A flat map's root class lists each top-level instance: 42 KB for the
100,000-register flat shape (1,563 blocks). For a database exported without
the loader, ``write_typed_module(load_database("out_dir"), "out_dir")`` adds it.

Known limits
------------

* No interactive runtime extras on the data backend.
* Native output for arrays of ``mem`` instances does not export yet; the data
  backend handles them.
* Transport latency (JTAG, SSH) is not measured in CI; only round-trip counts
  with fake transports are.
