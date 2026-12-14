"""Build-free SystemRDL register access.

Example::

    export_datadriven(compiler.elaborate(), "chip_db")
    soc = load("chip_db", master=MockMaster())
    soc.blk[3].control.modify(enable=1)

No generated Python/C++ modules, chip-specific shared libraries, or compiler are
needed to load the exported NPZ. Masters and immutable values are shared with
the compiled backend. ``read(raw=True)`` skips immutable value construction.

The export also writes an optional typed loader beside the NPZ (``<soc>.py``
plus a ``.pyi`` with one class per structural type): ``import chip`` then
``chip.load(master=...)`` gives type checkers every register, field, memory and
array of the design.
"""

from .database import RegisterDatabase, build_database, export_datadriven, load_database
from .runtime import Field, Memory, Node, NodeArray, Register, create, load
from .stubs import write_typed_module

__all__ = [
    "Field",
    "Memory",
    "Node",
    "NodeArray",
    "Register",
    "RegisterDatabase",
    "build_database",
    "create",
    "export_datadriven",
    "load",
    "load_database",
    "write_typed_module",
]
