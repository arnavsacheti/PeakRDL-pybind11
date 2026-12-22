Arrays
======

.. note::

   This page describes the **target API** for register, regfile, and field
   arrays. It is aspirational and tracks the design sketch; not every behavior
   is wired up in the current release.

Overview
--------

SystemRDL arrays apply to ``reg``, ``regfile``, ``field``, and ``addrmap``
nodes. The Python model treats every array as a *typed* ``Sequence``: it has
a length, supports integer and slice indexing, iterates lazily, and
participates in ``in`` membership tests. Arrays are bus-bound — every element
access remains a real handle that issues bus transactions when read or
written.

Multi-dimensional RDL arrays (``reg my_reg[4][16]``) are exposed both as
chained subscripts (``my_reg[2][5]``) and as native tuple index
(``my_reg[2, 5]``), with a NumPy-style ``.shape`` attribute reporting the
dimensions.

Single dimension
----------------

A 1-D array is the common case: ``soc.dma.channel`` below is a
``ChannelArray`` of length 8.

.. code-block:: python

   soc.dma.channel               # ChannelArray, len=8
   soc.dma.channel[3]            # one channel
   soc.dma.channel[-1]           # last
   soc.dma.channel[2:6]          # ChannelSlice (still bus-bound)
   list(soc.dma.channel)         # iterate
   3 in soc.dma.channel          # by index

Negative indices count from the end, slicing yields a ``ChannelSlice`` that
remains bus-bound (no values are read until you ask), and iteration produces
each element in order.

Multi-dimension
---------------

For multi-dimensional RDL arrays, both tuple index and chained subscripts
are supported. The ``.shape`` attribute reports the array's dimensions as a
tuple, mirroring ``numpy.ndarray.shape``.

.. code-block:: python

   # rdl: reg my_reg[4][16];
   soc.regblock.my_reg[2, 5]              # tuple index — natural for users
   soc.regblock.my_reg[2][5]              # also supported
   soc.regblock.my_reg.shape              # (4, 16)

Nested arrays
-------------

Native modules wrap arrays below regfiles and addrmaps in the same
``ArrayView`` surface as arrays at the SoC root, including arrays inside
arrayed blocks:

.. code-block:: python

   soc.blk.regs[2].write(7)
   soc.blk.regs[1:3].read()
   soc.blocks[1].regs[0, 2].write(9)
   soc["blocks[1].regs[0][2]"].read()

Each parent instance owns a distinct view with its own addresses. Nested
regfile arrays and multiple levels of arrayed parents are supported too.

View metadata
-------------

``view.info.shape``, ``view.info.strides`` and ``view.info.address`` describe
the selected view, not the parent array. Strides are in bytes; slicing
multiplies each surviving axis's stride by its step, and integer indexing
removes that axis. ``view.stride`` is the last surviving axis's stride.
For 32-bit entries, ``soc.lut[::2].info.strides == (8,)`` and, for a
``matrix[2][3]``, ``soc.matrix[:, 1].info.strides == (12,)``.

A length-one slice retains its selected stride. An empty slice also retains
its stride and the address calculated from its normalized slice start,
even when that address lies just outside the declared array. Neither case
needs bus access or a second element to infer the stride.

Attribute projection accepts declared members only: ``soc.lut.mode`` projects
field ``mode``, while ``soc.lut.nonexistent`` immediately raises
``AttributeError`` (and ``hasattr`` returns ``False``), including on empty
slices.

Bulk reads and writes
---------------------

Indexing a register array with a slice returns an ``ArrayView``. An
``ArrayView``:

- Coalesces reads into bursts when the master supports it.
- Returns ``ndarray[uint64]`` for native register arrays; projected one-bit
  fields return ``bool`` arrays.
- ``structured_read()`` returns one column per declared register field, with
  ``bool`` for one-bit fields and ``uint64`` for wider fields. Empty slices
  retain the structured dtype and their full shape.

Register-array assignment and scalar ``Register.write`` mask integer words
to the register width before sending them to the master, including negative
and over-wide Python integers. ``raw=True`` on a scalar write skips typed
dispatch, not width masking. Field writes instead reject out-of-range values.

NumPy is a hard runtime dependency — bulk array reads, memory bursts, and
the buffer protocol are first-class.

.. code-block:: python

   # Read all 64 entries of a lookup table
   vals = soc.lut.entry[:].read()                # ndarray[uint32], shape (64,)

   # Read one field across the array
   enables = soc.dma.channel[:].config.enable.read()   # ndarray[bool], shape (8,)

   # Write same value to all (equivalent forms)
   soc.lut.entry[:] = 0
   soc.lut.entry.write(0)

   # Write per-element
   soc.lut.entry[:] = np.arange(64)

   # Modify one field across the array
   soc.dma.channel[:].config.modify(enable=0)    # 8 RMWs (or 1 burst-RMW if supported)

   # Filter
   [c for c in soc.dma.channel if c.config.enable.read()]

The ``.modify(**fields)`` form on an ``ArrayView`` runs one RMW per element
by default and collapses to a single burst-RMW when the master advertises
that capability — see :doc:`/bus_layer` for details on burst negotiation
and the ``soc.batch()`` context that lets you queue many such operations.

Software permissions are identical to scalar access: a read-only register
array rejects ``write(...)``, slice assignment and ``modify(...)``; a
write-only array rejects ``read()``. Projected fields retain their own
permissions, and refusals raise ``AccessError`` before any bus access,
including on empty selections. See :doc:`errors`.

Field arrays
------------

.. note::

   SystemRDL has no separate ``field foo[N]`` array syntax. The
   ``mode[16]`` shape in RDL declares a **width-16 field**, not an
   array of sixteen fields. The Python surface therefore reaches the
   per-bit handles through the ``bits`` accessor on the (already
   multi-bit) field — there is no separate ``FieldArray`` class.

A register that packs sixteen single-bit mode flags as ``mode[16]``
exposes a ``BitsAccessor`` at ``field.bits``. The accessor supports the
same indexing, slicing, iteration, and ``__setitem__`` semantics as a
register array. Single-bit reads return ``bool``; slice reads return
``ndarray[bool]``; bulk writes coalesce into a single read-modify-write
on the parent register:

.. code-block:: python

   soc.gpio.mode.bits               # BitsAccessor, len=16
   soc.gpio.mode.bits[5].read()     # one bit -> bool
   soc.gpio.mode.bits[:].read()     # ndarray[bool], shape (16,)
   soc.gpio.mode.bits[0:8].write(0xAA)  # bitmask write across the slice
   soc.gpio.mode.bits[3:8] = 0b10101    # __setitem__ sugar
   for bit in soc.gpio.mode.bits:   # iterate BitProxy handles
       ...

The :class:`~peakrdl_pybind11.runtime.bits.BitsAccessor` (and the
:class:`~peakrdl_pybind11.runtime.bits.BitProxy` /
:class:`~peakrdl_pybind11.runtime.bits.BitsRangeProxy` handles it returns)
is wired automatically onto every multi-bit field instance via the
``runtime/bits.py`` registration hook. The sketch's ``FieldArray`` name
and this runtime's ``BitsAccessor`` shape describe the same feature.

See also
--------

- :doc:`/memory` — memory regions, bursts, and the NumPy buffer protocol.
- :doc:`/bus_layer` — how ``soc.batch()``, masters, and burst capability
  back the array fast paths described above.
- :doc:`backends` (§"Array views") — the same views on the build-free data
  backend, where slicing is O(1) and bulk I/O is batched.
