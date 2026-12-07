Derived signoff suites
======================

The build-free database can drive reset and software-access-policy checks
without hand-written per-register tests or a chip-specific C++ build::

   python -m peakrdl_pybind11.signoff --rdl chip.rdl -o evidence
   python -m peakrdl_pybind11.signoff --db chip_db -o evidence \
       --power-domain core --security-domain secure

The default master is a reset-seeded, vectorized ``PolicySimulator``. It
models RO/RW/WO, write-once, read-clear/read-set, write-one/zero clear/set/toggle,
and strict SystemRDL ``wclr``/``wset`` (any write clears/sets the entire field).
It is separate from legacy ``SimMaster``'s documented per-bit convention.
The simulator verifies suite/transport behavior, **not actual silicon**.

Programmatic use
----------------

.. code-block:: python

   from systemrdl import RDLCompiler
   from peakrdl_pybind11.datadriven import build_database
   from peakrdl_pybind11.signoff import PolicySimulator, RunConfig, register_udps, run

   compiler = RDLCompiler()
   register_udps(compiler)
   compiler.compile_file("chip.rdl")
   db = build_database(compiler.elaborate())
   result = run(db, PolicySimulator(db), config=RunConfig(destructive_reads=True))
   result.write_reports("evidence")
   assert result.successful
   assert result.coverage["fields"].closed

``SignoffAdapter(db, master)`` is the small backend-independent seam. It uses
``read_many``/``write_many`` in bounded transport batches (or the simulator's
NumPy batch equivalents), not generated register objects. Native generated
SoCs can use exactly the same DB and Python master they attach via their
module's ``wrap_master``. This checks the master's register interface, not
the generated navigation code, and does not enumerate native proxies.
Addresses are absolute; paths preserve multidimensional array indices.
Raw memory words are not register instances; explicitly declared register
children of memories are included. Aliased register start addresses are
rejected rather than assigned ambiguous evidence.

Domains and exclusions
----------------------

``register_udps(compiler)`` registers three string-valued UDPs on addrmap,
regfile, register, memory and field components:

* ``power_domain = "core"``
* ``security_domain = "secure"``
* ``signoff_skip = "starts DMA; not safe for generic probes"``

Equivalent UDP declarations can live in the RDL instead: omit the programmatic
registration, or pass ``--declared-udps`` to the signoff CLI. These annotations
survive ordinary data-backend export and NPZ reload. All annotated ancestor
domains must be enabled explicitly; nested domains are cumulative, not
replacement labels. Unannotated registers require no domain configuration.
A field-level exclusion or disabled domain gates its whole register, because
a full-register bus transaction can otherwise affect excluded siblings.
Skipped evidence records the exact domain or exclusion reason. Old NPZ files
remain loadable, but cannot retrospectively recover annotations/provenance
that were never exported: regenerate them for revision-bound signoff.

Hardware safety
---------------

Choose a user-provided zero-argument master factory explicitly::

   python -m peakrdl_pybind11.signoff --db chip_db --hardware \
       --master lab.transport:connect --no-side-effects -o observations

Hardware mode initially performs only non-destructive reset observations.
``--allow-writes`` separately authorizes raw write probes, including attempts
to write read-only fields; ``--destructive-reads`` separately opts in to
read-clear/read-set registers. Read-only/reset observations run first,
non-destructive-register write tests next, and destructive-read registers
last. ``--no-side-effects`` overrides both permissions. The runtime's active
``no_side_effects()`` context also prevents destructive reads.

The caller must reset and quiesce the device before the run and enable its
power/security domains physically; the allowlists do not switch hardware.
No resets, unlock operations, hardware stimuli, retries, or state restoration
are inferred. Write-once and special-write probes can be irreversible. Use
``signoff_skip`` for control registers unsafe to probe. User-defined effects
and singlepulse timing have no generic oracle; unsafe collateral probes are
withheld. Unobservable write-only fields, missing/nonconstant resets, and
fields for which no write probe is predicted to change every bit (special
policies whose initial state cannot sensitize them, or a write-once field
whose only effective write changes nothing) are reported **unchecked**, never
silently passed. Hardware transport latency is not verified by simulator/CI
measurements.

Evidence and coverage
---------------------

``signoff.json`` and ``signoff.xml`` (JUnit) contain exactly one final record
for every register and field. Field records retain separate reset and access
checks, including expected/observed values and phase on failure. Final status
priority is failed, unchecked, skipped, passed, so a passed write test cannot
hide a missing reset. Register status aggregates its fields. A run with
unchecked/skipped entries can be successful but is **not full coverage**.
Transport exceptions are failures, not retry passes.

Both reports carry absolute addresses, RDL paths, SHA-256 source hashes,
the source checkout's Git revision when available, the tool version and a
hash of the complete database. Source hashes describe export-time bytes,
not files read again at report time. ``git_revision_basis`` distinguishes
a revision recorded in a DB from a checkout revision observed at run time;
it never implies that old exported bytes match a subsequently moved HEAD.
JUnit represents unchecked cases as skipped, retaining the distinct status
in testcase properties and JSON.

Accounting independently counts DB multiplicities and requires
``passed + failed + skipped + unchecked == total`` separately for registers
and fields. Pending, missing or reasonless results fail accounting. Report
serialization is streaming; the run stores compact NumPy status columns,
not millions of Python testcase objects. Exit status is 1 on test failures;
an accounting error also prevents successful completion.

Measured cost
-------------

For the 1,048,576-register arrayed map from ``benchmarks/scaling.py``
(4,194,304 fields), ``run(db, PolicySimulator(db))`` takes about 0.29 s and
the process peaks at 228 MiB RSS. Writing the evidence dominates:
``signoff.json`` is 1.1 GB and ``signoff.xml`` 1.2 GB, which take another
~35 s, so ``python -m peakrdl_pybind11.signoff --db`` on that database takes
about 37 s end to end (220 MiB peak RSS). Medians of three runs on an Apple M3
Max with CPython 3.13.2, at main 53df797 with #149 and #150 merged. Simulator
timings say nothing about hardware transport latency.
