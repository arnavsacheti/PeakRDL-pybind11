"""Data model shared by the exporter and its templates.

Everything here is declarative: reserved-word tables, the ``Nodes`` collector
shape that ``Pybind11Exporter._collect_nodes`` fills, and the small helpers that
describe array layout. Keeping it out of ``exporter.py`` leaves that module
about orchestration (collect -> render -> write).
"""

import keyword
from typing import TypedDict

from systemrdl.node import (
    AddrmapNode,
    FieldNode,
    MemNode,
    RegfileNode,
    RegNode,
    SignalNode,
)

# Words that cannot be used as identifiers in either Python or C++.
#
# We deliberately use only ``keyword.kwlist`` (hard Python keywords) and skip
# ``keyword.softkwlist`` -- soft keywords like ``_``, ``match``, ``case``,
# ``type`` are only reserved in specific syntactic contexts (e.g. match-case
# patterns) and remain valid identifiers everywhere else. Mangling them
# would, for example, turn the bare ``_`` field into ``__``, which is more
# disruptive than helpful.
_RESERVED_WORDS: frozenset[str] = frozenset(
    set(keyword.kwlist)
    | {
        # C++ keywords / reserved identifiers that could collide with an RDL
        # inst_name. Not exhaustive -- focused on commonly-used names.
        "alignas",
        "alignof",
        "and",
        "and_eq",
        "asm",
        "auto",
        "bitand",
        "bitor",
        "bool",
        "break",
        "case",
        "catch",
        "char",
        "char8_t",
        "char16_t",
        "char32_t",
        "class",
        "compl",
        "concept",
        "const",
        "consteval",
        "constexpr",
        "constinit",
        "const_cast",
        "continue",
        "co_await",
        "co_return",
        "co_yield",
        "decltype",
        "default",
        "delete",
        "do",
        "double",
        "dynamic_cast",
        "else",
        "enum",
        "explicit",
        "export",
        "extern",
        "false",
        "float",
        "for",
        "friend",
        "goto",
        "if",
        "inline",
        "int",
        "long",
        "mutable",
        "namespace",
        "new",
        "noexcept",
        "not",
        "not_eq",
        "nullptr",
        "operator",
        "or",
        "or_eq",
        "private",
        "protected",
        "public",
        "register",
        "reinterpret_cast",
        "requires",
        "return",
        "short",
        "signed",
        "sizeof",
        "static",
        "static_assert",
        "static_cast",
        "struct",
        "switch",
        "template",
        "this",
        "thread_local",
        "throw",
        "true",
        "try",
        "typedef",
        "typeid",
        "typename",
        "union",
        "unsigned",
        "using",
        "virtual",
        "void",
        "volatile",
        "wchar_t",
        "while",
        "xor",
        "xor_eq",
        # Identifiers used by the generator itself; collisions would shadow
        # generated members.
        "Master",
        "RegisterBase",
        "FieldBase",
        "NodeBase",
        "MemoryBase",
        # Overridden inside generated register classes; a same-named field
        # member would be a redeclaration rather than a harmless shadow.
        "rmw_side_effect_mask",
        "rmw_neutral_ones",
    }
)

# Public/imported identifiers emitted by ``stubs.pyi.jinja``. Named RDL
# protocols share that module namespace, so their generated names must never
# shadow these declarations.
_STUB_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "AccessOp",
        "Annotated",
        "Callable",
        "CallbackMaster",
        "FieldBase",
        "FieldInt",
        "IntEnum",
        "Iterator",
        "Literal",
        "Master",
        "MmapMaster",
        "MockMaster",
        "NodeBase",
        "Protocol",
        "Range",
        "RegisterBase",
        "RegisterInt",
        "RegisterIntEnum",
        "RegisterIntFlag",
        "RegisterWriteOnlyContext",
        "Sequence",
        "Transaction",
        "TypedDict",
        "Unpack",
        "create",
        "overload",
    }
)

NamedTypeKey = tuple[str, int, str]


class RegArrayInfo(TypedDict):
    """Metadata for an arrayed RDL register (Phase 1 of Tier 3 array support).

    ``node`` is the unrolled-shape entry view (``current_idx`` set to
    index 0) so the rest of the pipeline can walk fields with absolute
    addresses for index 0; the C++ ``ArrayBase`` constructor then
    reconstructs each entry's absolute offset at runtime via
    ``offset_ + i * stride``. ``dimensions`` is a list of ints (e.g.
    ``[8]`` for ``reg foo[8]``); Phase 1 always has length 1. Phase 3
    (#138) added ``strides`` for multi-dim support, but kept the
    Phase 1 ``stride`` field populated with the innermost-axis stride
    so back-compat consumers keep working.
    """

    node: RegNode
    dimensions: list[int]
    stride: int
    relative_offset: int


class ArrayInfo(TypedDict):
    """Unified metadata for an arrayed RDL node (register or regfile).

    Phase 2 (issue #138) extended the Phase 1 ``RegArrayInfo`` shape
    with a ``kind`` discriminator. Phase 3 added per-axis ``strides``
    (a list of ints, length == ``len(dimensions)``); the back-compat
    ``stride`` (singular) field is preserved as the innermost-axis
    stride for any consumer that still reads it. Templates iterate
    ``nodes["arrays"]`` and filter by ``kind`` (``"reg"`` /
    ``"regfile"``) when their emission differs.

    ``node`` is the unrolled-shape entry view (``current_idx`` set to
    index 0) so the pipeline can walk children at absolute addresses
    for index 0; ``ArrayBase`` then reconstructs each entry's absolute
    offset at runtime via ``offset_ + i * stride``. ``dimensions`` is
    a list of ints; Phases 1+2 always had length 1, Phase 3 allows N.

    For an ``N``-dim array, ``strides[-1]`` is the innermost-axis stride
    (entry size for register arrays, regfile size for regfile arrays)
    and each outer entry multiplies by the next-inner dimension —
    ``strides[i] = strides[i+1] * dimensions[i+1]``. The C++ side
    consumes this list to construct one nested ``ArrayBase`` subclass
    per axis, with each level's ctor pre-filling its own size + stride.
    """

    kind: str
    node: RegNode | RegfileNode | AddrmapNode
    dimensions: list[int]
    stride: int
    strides: list[int]
    relative_offset: int


class NamedTypeInfo(TypedDict):
    """One named SystemRDL definition reachable from the exported root.

    ``node`` is a representative elaborated instance. It supplies the child
    shape used to render the structural Python protocol. ``effective_name``
    is the compiler-provided elaborated type name. It is an identity key for
    this exporter, not a complete fingerprint of the component interface.
    """

    declared_name: str
    effective_name: str
    python_name: str
    kind: str
    node: RegNode | RegfileNode | AddrmapNode


class Nodes(TypedDict):
    addrmaps: list[AddrmapNode]
    regfiles: list[RegfileNode]
    regs: list[RegNode]
    # First representative of each register/field structural interface.
    # ``regs`` remains the complete instance-path list for runtime metadata
    # and post-export plugins; only this list emits native classes.
    reg_types: list[RegNode]
    fields: list[FieldNode]
    mems: list[MemNode]
    flag_regs: list[RegNode]
    enum_regs: list[RegNode]
    # RDL ``signal`` declarations under any AddrmapNode / RegfileNode.
    # Consumed by ``runtime.py.jinja`` to populate the per-SoC signal
    # registry that ``runtime.signals._attach_signals`` reads at
    # create() time. Signals have no relevant descendants for the
    # exporter, so the collector never recurses into a SignalNode.
    signals: list[SignalNode]
    # Per-register flag/enum members: keyed by id(reg) -> [(name, value), ...].
    # Populated for entries in flag_regs and enum_regs.
    register_members: dict[int, list[tuple[str, int]]]
    # Per-field RDL ``encode`` enums: keyed by field path -> [(name, value), ...].
    # Populated when a FieldNode has a non-None ``encode`` property pointing
    # at a systemrdl ``UserEnum``. Consumed by ``runtime.py.jinja`` to emit
    # one ``IntEnum`` per encoded field (sketch §8.1). Orthogonal to the
    # register-level ``is_flag`` / ``is_enum`` mechanism.
    #
    # Keyed by path string (not ``id(field)``) because systemrdl's
    # ``RegNode.fields()`` returns fresh ``FieldNode`` wrappers every call —
    # identity is per-iteration, but ``get_path()`` is stable.
    field_encodes: dict[str, list[tuple[str, int]]]
    # Unified arrayed-node list (Phase 2 of Tier 3 array support;
    # issue #138). Each entry carries a ``kind`` (``"reg"`` /
    # ``"regfile"``) discriminator plus the underlying entry-type node,
    # dimensions, stride, and relative-offset. Templates iterate
    # ``nodes["arrays"]`` and filter by ``kind`` where their emission
    # differs (e.g. ``descriptors/arrays.hpp.jinja`` emits only
    # ``kind == "reg"`` because regfile-array typedefs need
    # ``<rf>_t`` to be complete and therefore live in a separate
    # partial included after ``regfiles.hpp.jinja``).
    #
    # Consumed by:
    #
    # * ``descriptors/arrays.hpp.jinja`` — emits ``<reg>_array_t :
    #   ArrayBase<<reg>_t>`` per ``kind == "reg"`` entry.
    # * ``descriptors/regfile_arrays.hpp.jinja`` — emits
    #   ``<rf>_array_t : ArrayBase<<rf>_t>`` per ``kind == "regfile"``
    #   entry. Included **after** ``regfiles.hpp.jinja`` so
    #   ``std::vector<<rf>_t>`` sees the complete type.
    # * ``bindings_main.cpp.jinja`` / ``bindings.cpp.jinja`` — emit the
    #   per-array pybind11 binding (``__len__``, int/slice ``__getitem__``,
    #   ``__iter__``, ``shape``, ``stride``).
    # * ``runtime.py.jinja`` — emits the ``_ARRAY_PATHS`` list and a
    #   post-create hook that swaps the raw C++ array node for an
    #   :class:`ArrayView` wrapper.
    #
    # Current scope: 1-D and multi-dim register / regfile / addrmap
    # arrays at the SoC root or under non-arrayed parents. Field arrays
    # use a separate ``FieldArray`` runtime wrapper (Phase 4 of issue
    # #138) and aren't tracked here.
    arrays: list["ArrayInfo"]
    # Phase 1 back-compat alias. Populated as the ``kind == "reg"``
    # subset of ``arrays``; downstream code that hasn't been migrated
    # to the unified list can still iterate ``reg_arrays``.
    reg_arrays: list["RegArrayInfo"]
    # Named definitions, deduplicated by elaborated component kind and type
    # name. Consumed by the .pyi generator to emit structural protocols for
    # reusable RDL types such as ``channel_regs``.
    named_types: list["NamedTypeInfo"]


def _compute_per_axis_strides(dimensions: list[int], inner_stride: int) -> list[int]:
    """Compute per-axis byte strides for a multi-dim arrayed node.

    ``dimensions`` is row-major (outermost first; e.g. ``[4, 8]`` for
    ``reg foo[4][8]``). ``inner_stride`` is the bytes between adjacent
    elements in the innermost axis — this is what ``systemrdl``'s
    ``array_stride`` reports for both 1-D and N-D arrays (verified
    empirically: ``foo[4][8]`` with 32-bit entries has
    ``array_stride == 4``, matching the inner-axis layout).

    The result is a list of the same length as ``dimensions``: the
    innermost entry is ``inner_stride``; each outer entry is the
    product of the next-inner entry's stride and the next-inner
    dimension. For ``[4, 8]`` with ``inner_stride=4`` the returned
    list is ``[32, 4]`` — the C++ outer ``ArrayBase`` ctor sees
    ``(count=4, stride=32)``, the inner sees ``(count=8, stride=4)``,
    and ``ArrayBase<ArrayBase<entry_t>>`` walks both levels correctly.

    A 1-D array reduces to ``[inner_stride]`` — back-compatible with
    Phase 1 / Phase 2 templates that read the (singular) ``stride``.
    """
    if not dimensions:
        return []
    strides = [0] * len(dimensions)
    strides[-1] = int(inner_stride)
    for i in range(len(dimensions) - 2, -1, -1):
        strides[i] = strides[i + 1] * dimensions[i + 1]
    return strides


def _array_info(kind: str, node: RegNode | RegfileNode | AddrmapNode) -> "ArrayInfo":
    """Describe an arrayed node for the ``ArrayBase<entry_t>`` codegen.

    Uses ``raw_address_offset`` because ``address_offset`` raises on an un-indexed
    array; the C++ side derives each entry's offset from this base plus ``i * stride``.
    ``stride`` is the innermost-axis stride (kept for 1-D consumers); ``strides``
    carries the full per-axis chain.
    """
    dims = list(node.array_dimensions or [])
    inner_stride = node.array_stride
    if inner_stride is None:  # unreachable for arrays, but the stub types say Optional
        inner_stride = int(node.size)
    strides = _compute_per_axis_strides(dims, int(inner_stride))
    return {
        "kind": kind,
        "node": node,
        "dimensions": dims,
        "stride": strides[-1] if strides else int(inner_stride),
        "strides": strides,
        "relative_offset": int(node.raw_address_offset),
    }


def _empty_nodes() -> "Nodes":
    """Fresh, empty collector for :meth:`Pybind11Exporter._collect_nodes`."""
    return {
        "addrmaps": [],
        "regfiles": [],
        "regs": [],
        "reg_types": [],
        "fields": [],
        "mems": [],
        "flag_regs": [],
        "enum_regs": [],
        "signals": [],
        "register_members": {},
        "field_encodes": {},
        "arrays": [],
        "reg_arrays": [],
        "named_types": [],
    }
