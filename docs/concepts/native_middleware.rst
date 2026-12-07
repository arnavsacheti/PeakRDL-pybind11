Prebuilt native middleware
==========================

The opt-in ``Native*`` masters remove Python master dispatch from generated
register accesses. They live in one optional package extension,
``peakrdl_pybind11._native``: neither a chip export nor a data-backend database
contains their implementation. Installing a platform wheel needs no compiler;
source installs attempt the extension but remain usable if compilation fails.
Set ``PEAKRDL_PYBIND11_NO_NATIVE=1`` while building/installing to omit it explicitly.

Opt in
------

Existing imports such as ``RecordingMaster``, ``ReplayMaster``, ``SimMaster`` and
``MockMaster`` still select the original Python implementations. Use the explicit
names below for a native chain; the same imports select Python fallbacks when the
optional extension is absent:

.. code-block:: python

   from peakrdl_pybind11.masters import (
       NativeMockMaster, NativeSimMaster, NativeCachingLayer,
       NativeObserverChain, NativeRecordingMaster, NativeReplayMaster,
       native_available,
   )

   print(native_available())
   sim = NativeSimMaster(NativeMockMaster())
   cache = NativeCachingLayer(sim)
   observers = NativeObserverChain(cache)
   recording = NativeRecordingMaster(observers)
   soc.attach_master(recording)

   observers.add_read(lambda event: print(event.path, event.value), where="*.status")
   cache.cache_for(soc.control, 0.05)
   value = soc.control.read()
   recording.save("session.ndjson")
   replay = NativeReplayMaster(recording)  # C++ log snapshot; no Python event list
   replay_from_disk = NativeReplayMaster.from_file("session.ndjson", strict=True)

Generated modules must be regenerated to gain the capsule adapter. With a new
export, ``soc.attach_master(native_stack)`` and
``soc.attach_master(chip.wrap_master(native_stack))`` both use it. The data backend
accepts the same stack directly, including ``load(path, master=stack)``.
Generated SoCs also normalize plain Python masters and Routers through
``wrap_master`` before attachment; only capsule-bearing masters use the native ABI.
Generated native transports also export the same capsule, so
``NativeSimMaster(chip.MockMaster())`` stays native across both binaries; Python
subclasses of the generated abstract ``Master`` still use their usual trampoline.
Attachment propagates through the chain and builds simulator metadata once, automatically.
Attaching a ``Router``, directly or through ``soc.attach_master(stack, where=...)``,
passes the SoC to each routed master once, including masters routed later; masters
behind an address window are skipped because they see window-local addresses.
Explicit ``sim.attach_soc(soc)`` replaces the model map without changing storage.
For injected hardware state, write the simulator's ``inner`` master directly;
normal ``sim.write`` deliberately applies software side effects.

Native simulation matches the Python model: ``rclr``/``rset`` return prior storage;
``woclr``/``wclr`` and ``woset``/``wset`` are per-bit clear/set; ``wzc``/``wzs`` act
on zero bits; singlepulse bits clear after writes. Unmodeled tokens remain
pass-through. This preserves the project's per-bit ``wclr`` convention, rather
than changing it to SystemRDL's any-write-clears-all interpretation. Native bus
words and fields are limited to 64 bits.

Cache and observer contracts
----------------------------

``cache.cache_for(register_or_address, seconds)`` starts an explicit window. Its
first read fetches from the inner master; subsequent same-width reads hit until
expiry. The expiry instant is excluded. Expired windows do not renew themselves.
A width change fetches again. Writes invalidate before touching the transport,
even if the write fails. ``invalidate_cache(address)`` drops one entry;
``invalidate_cache()`` drops all. Known volatile/destructive registers are refused
at attachment-derived addresses, including integer-address requests. Without SoC
metadata an integer address is an explicit policy decision by the caller.

``cache.read(address, width, raw=True)`` bypasses that layer without consulting or
populating it. In contrast, ``reg.read(raw=True)`` bypasses the *register runtime's*
value wrapping/cache, not bus middleware further down the chain. Do not place a
cache in front of destructive reads unless metadata has been attached.

Observer ``add_read``/``add_write`` registrations support the existing glob or
predicate ``where=`` filters, ordered dispatch, identity-based first removal,
``clear()``, ``read_hooks``/``write_hooks`` and ``with observers.observe() as scope``.
They emit the existing ``runtime.observers.Event`` objects. Callback exceptions
propagate after the bus operation. A read observer does not introduce Python work
on writes (or vice versa); with no matching operation registered, no event, clock
callback, path resolver or Python observer dispatch is performed. Native metadata
attachment supplies paths for both backends. Optional ``path_resolver=`` and
``clock=`` callbacks are useful for custom routing and deterministic tests.
``NativeCachingLayer(..., clock=...)`` also supports a deterministic clock; using
one deliberately adds a Python call when a live cache window is checked. The clock
and inner transports may re-enter either cache layer (``invalidate_cache``,
``cache_for``, ``attach_soc``): a read re-checks its window afterwards and fills
only the window it started from, and ``cache_for`` applies policy after the clock.

Architecture and compatibility
------------------------------

The wheel and per-chip binaries do **not** share C++ classes or pybind11 type
registries. Every native object provides ``__peakrdl_master_capsule__()`` named
``peakrdl_pybind11.master.v1``. The plain-C table in ``templates/master_abi.h``
contains a version, structure size, opaque context, scalar read/write functions,
array-based batched read/write functions, and a context destructor. Only integer
arrays, counts and pointers cross the boundary, never STL objects or exceptions.
The generated ``CapsuleMaster`` retains the capsule and Python owner; the capsule
retains the native stack until its last consumer releases it. Consumers reject
unknown versions and incomplete tables before use. Calls require the GIL. Errors
return a status with a Python exception set, which the receiving binary raises
using its own pybind11 build. A lab's compiler, standard library and pybind11
version may therefore differ from those used for the wheel.
Integration tests also build a split chip module with an independent pybind11
internals registry and exercise capsule calls in both directions.

Inside the extension, ``MiddlewareMaster`` owns its inner master. Its default
scalar contract is ``before_read -> inner.read -> after_read`` and
``before_write -> inner.write -> after_write``; all four virtual hooks are no-ops
by default. After-hooks run only on successful operations. Simulation and caching
override access flow where they need storage transformations or short-circuiting.
Recording delegates batches before logging their individual results, matching the
Python recorder's success/error ordering. The data backend calls the object's
bound read/write/batch methods directly instead of using a capsule adapter.
Native masters also provide ``MasterBase``'s default ``peek(address, width)``, a
plain ``read``, so the data backend's ``reg.peek()`` treats them like Python masters.

An all-native stack in a generated module has zero Python *master* crossings per
access. Python register shims and the initiating Python call still have their
usual cost. A Python inner transport, Python observer or injected Python clock
necessarily reintroduces calls at that layer. OpenOCD/SSH remain Python: their
transport latency usually dwarfs dispatch, so batching is the more useful win.

Native virtual dispatch intentionally ignores Python subclasses' ``read``/``write``
overrides when reached through the capsule or another native layer. Use a Python
master as an inner transport when custom Python behavior is required, or retain
the original Python classes. Do not expect arbitrary monkeypatches or automatic
``soc.observers`` registrations to intercept a native C++ stack; use an explicit
``NativeObserverChain``. Keep callback subscriptions only as long as needed and
remove/clear callbacks that capture their own chain or SoC.

``recording.events`` materializes a detached Python ``list[dict]`` on each access;
editing it does not edit the C++ log. ``clear()`` clears the recorder. Native replay
accepts a native or Python recorder, a replay or an event sequence, copies a stable
log snapshot and preserves strict/loose cursor and mismatch-error
semantics. Persistence remains Python JSON/NDJSON; streaming ``file=`` and flush
policies remain on the original ``RecordingMaster``. There is no JSON work in the
native in-memory hot path.

Measured trade-offs
-------------------

The package extension is compiled once at installation/wheel-build time. Chip
exports gain only the small ABI adapter, not one implementation per middleware;
this avoids the issue's proposed cumulative per-chip build-time increase.

The following warm measurements used CPython 3.13, Apple arm64, the same flat
1024-register map with a write-one-set field, and a Release CMake chip build.
Each cell is **read / write microseconds per access**, the median of five runs of
10,000 accesses. Reads use ``raw=True`` to exclude value construction. Attachment,
metadata building, JSON and event-list conversion are outside the timed region.
Cache reads are hits; subsequent timed writes invalidate their windows.

.. list-table:: Warm access latency (microseconds)
   :header-rows: 1

   * - Stack
     - Generated native chip
     - Data backend
   * - Python MockMaster
     - 1.336 / 1.528
     - 0.171 / 0.213
   * - Native MockMaster
     - 0.163 / 0.543
     - 0.176 / 0.226
   * - Python RecordingMaster
     - 1.565 / 1.737
     - 0.360 / 0.394
   * - Native RecordingMaster
     - 0.176 / 0.566
     - 0.181 / 0.227
   * - Python SimMaster
     - 1.440 / 2.736
     - 0.249 / 1.386
   * - Native SimMaster
     - 0.163 / 0.560
     - 0.177 / 0.226
   * - Python cache hit
     - 1.396 / 1.534
     - 0.185 / 0.250
   * - Native cache hit
     - 0.169 / 0.545
     - 0.187 / 0.227
   * - Python observers, idle
     - 1.454 / 1.577
     - 0.209 / 0.257
   * - Native observers, idle
     - 0.164 / 0.552
     - 0.177 / 0.226
   * - Python observers, one read hook
     - 1.897 / 1.556
     - 0.700 / 0.268
   * - Native observers, one read hook
     - 0.569 / 0.545
     - 0.583 / 0.222
   * - Python recording/observers/cache/sim stack
     - 1.641 / 3.051
     - 0.408 / 1.652
   * - Native recording/observers/cache/sim stack
     - 0.211 / 0.610
     - 0.203 / 0.242

Materializing 10,000 native events cost 0.199 microseconds/event in this run.
That cost is paid on inspection, not recording. These are host measurements, not
performance guarantees. The data backend already has no generated-module
trampoline: native caching can be slightly slower than the simple Python cache,
while native simulation and multi-layer stacks still benefit substantially.
Python cache/observer rows use the stackable fallback adapters; their behavior is
differentially tested against the existing register cache and ObserverChain.
Reproduce with ``python benchmarks/bench_native_masters.py --number 10000 --repeat 5``.

Packaging CI builds platform wheels with cibuildwheel on Linux, Windows and macOS
for CPython 3.10–3.14, and tests that they actually contain the extension. The source
distribution remains the portable fallback for other platforms/architectures.
The normal Ubuntu/Windows test matrix requires the extension; a separate
extension-absent leg runs the same middleware behavior tests plus generated-module routing.
