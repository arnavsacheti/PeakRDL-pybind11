"""Data model shared by the exporter and its templates.

Everything here is declarative: reserved-word tables, the ``Nodes`` collector
shape that ``Pybind11Exporter._collect_nodes`` fills, and the small helpers that
describe array layout and generated identifiers. Keeping it out of
``exporter.py`` leaves that module about orchestration (collect -> render ->
write). The data backend's stub generator shares the identifier rules.
"""

import keyword
import re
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
        "software_access",
        "_check_modify",
        "RegisterAccess",
        "RegisterAccessError",
        "RegisterSideEffectError",
    }
)

# Public/imported identifiers emitted by ``stubs.pyi.jinja``. Named RDL
# protocols share that module namespace, so their generated names must never
# shadow these declarations.
_STUB_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "AccessOp",
        "Annotated",
        "Any",
        "Callable",
        "CallbackMaster",
        "FieldBase",
        "FieldInt",
        "IntEnum",
        "Iterator",
        "Literal",
        "Master",
        "MemView",
        "MemWindow",
        "MemoryBase",
        "MmapMaster",
        "MockMaster",
        "NDArray",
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
    node: RegNode | RegfileNode | AddrmapNode | MemNode
    dimensions: list[int]
    stride: int
    strides: list[int]
    relative_offset: int


class ChildInfo(TypedDict):
    """One named child of a generated container, memory, or the SoC class.

    Everything that differs between two instances of a shared class lives in
    the parent: the member's name, its relative offset and its instance-index
    offset. ``index`` counts from the parent's index base in the instance
    table (registers and memories, depth first); ``named`` is the child's
    named-definition key, resolved to the ``hint`` stub annotation once named
    types are finalized.
    """

    name: str
    rdl_name: str
    cls: str
    offset: int
    index: int
    named: NamedTypeKey | None
    hint: str


class ContainerTypeInfo(TypedDict):
    """A generated regfile/addrmap class, shared by structurally identical instances."""

    kind: str
    cls: str
    node: RegfileNode | AddrmapNode
    children: list[ChildInfo]


class MemoryTypeInfo(TypedDict):
    """A generated memory-window class.

    ``stride`` is the byte distance between words (SystemRDL's power-of-two
    storage slot); ``word_bytes`` is the access width the master sees.
    ``children`` are the memory's declared (virtual) registers.
    """

    kind: str
    cls: str
    node: MemNode
    children: list[ChildInfo]
    entries: int
    stride: int
    word_bytes: int
    width: int
    readable: bool
    writable: bool


class ArrayLevel(TypedDict):
    """One axis of a generated array: ``ArrayBase<value>`` with fixed count and stride."""

    cls: str
    value: str
    count: int
    stride: int
    outer: bool


class ArrayTypeInfo(TypedDict):
    """A generated (possibly multi-dimensional) array class chain.

    ``levels`` lists the axes innermost first; only the outermost level
    carries the user-facing name, every level hands its entries the element
    name and instance index it received.
    """

    kind: str
    cls: str
    node: RegNode | RegfileNode | AddrmapNode | MemNode
    entry: str
    dimensions: list[int]
    levels: list[ArrayLevel]


NodeTypeInfo = ContainerTypeInfo | MemoryTypeInfo | ArrayTypeInfo

# Instance-table layout of one generated container or memory class:
# ``(self_indexed, ((rdl_name, array_suffix, index_offset, child_layout), ...))``.
# Memories are self-indexed (their own index precedes their registers'); a
# child layout of -1 marks a register.
InstanceLayout = tuple[bool, tuple[tuple[str, str, int, int], ...]]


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
    # Every memory instance path, including memories without registers.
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
    # Arrayed nodes the generated runtime wraps in :class:`ArrayView`
    # (issue #138): registers, regfiles, addrmaps and memories, keyed by
    # instance path. Each entry carries a ``kind`` discriminator plus the
    # entry-type node, dimensions, per-axis strides and relative offset.
    # ``runtime.py.jinja`` renders them as ``_ARRAY_PATHS``. Register arrays
    # declared inside a memory are not listed: they stay raw native arrays.
    # The generated array *classes* come from ``node_types``. Field arrays
    # use a separate ``FieldArray`` runtime wrapper (Phase 4 of issue #138).
    arrays: list["ArrayInfo"]
    # Phase 1 back-compat alias. Populated as the ``kind == "reg"``
    # subset of ``arrays``; downstream code that hasn't been migrated
    # to the unified list can still iterate ``reg_arrays``.
    reg_arrays: list["RegArrayInfo"]
    # One entry per generated regfile/addrmap/memory/array class, shared by
    # every structurally identical instance, in dependency order (members
    # before the classes that hold them).
    node_types: list[NodeTypeInfo]
    # Members of the generated SoC class.
    top_children: list[ChildInfo]
    # Instance table backing ``info.name`` / ``info.path``: one layout per
    # generated container/memory class plus the root's, the root layout id
    # and path, and the number of indexed nodes (registers and memories).
    instance_layouts: list[InstanceLayout]
    instance_root: int
    instance_root_path: str
    instance_count: int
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


def _array_info(kind: str, node: RegNode | RegfileNode | AddrmapNode | MemNode) -> "ArrayInfo":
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
        "node_types": [],
        "top_children": [],
        "instance_layouts": [],
        "instance_root": -1,
        "instance_root_path": "",
        "instance_count": 0,
        "named_types": [],
    }


def _sanitize_identifier(name: str) -> str:
    """Sanitize a name to be a valid Python/C++ identifier.

    Replaces non-identifier characters with underscores, prefixes a
    leading digit, and appends a ``_kw`` suffix to any sanitized
    name that collides with a Python or C++ reserved word.

    The ``_kw`` suffix (rather than the historical bare ``_``) keeps
    the disambiguator injective: a user-supplied identifier named
    ``class_`` and the keyword ``class`` no longer collapse to the
    same output. Python has no keyword ending in ``_kw``, so the
    new suffix never produces a fresh collision against a stem
    that's itself a keyword.
    """
    name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    if name and name[0].isdigit():
        name = "_" + name
    if name in _RESERVED_WORDS:
        name = name + "_kw"
    return name or "soc"
