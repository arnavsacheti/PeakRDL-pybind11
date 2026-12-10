"""Typed loader for an exported register database: ``<soc>.py`` plus ``<soc>.pyi``.

:func:`export_datadriven` writes both beside ``registers.npz``. The stub has one
class per structural type of the database and one per array element type and
rank, never one per instance path, so its size follows the number of distinct
layouts and their member lists, not array sizes or repeated blocks. The classes
subclass the runtime proxies and exist only for type checkers;
``<soc>.load()`` returns ordinary :mod:`peakrdl_pybind11.datadriven` nodes.
"""

from __future__ import annotations

import keyword
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import cast

from .database import CONTAINER, FIELD, MEMORY, REGISTER, WRITE, RegisterDatabase
from .runtime import Node, NodeArray, create

# Names the stub's annotations use inside class bodies. A child declared under one
# of them would shadow it there, so such children stay reachable as node["name"].
_ANNOTATION_NAMES = frozenset(
    {
        "ArrayLike",
        "EllipsisType",
        "Field",
        "Iterator",
        "Literal",
        "Memory",
        "NDArray",
        "Node",
        "NodeArray",
        "Register",
        "SupportsIndex",
        "int",
        "np",
        "overload",
        "slice",
        "str",
        "tuple",
    }
)
# Module-level names of the generated files; generated classes and enums avoid them.
_MODULE_NAMES = _ANNOTATION_NAMES | {"DATABASE", "IntEnum", "MasterBase", "Path", "_load", "load"}
_BASES = {CONTAINER: "Node", REGISTER: "Register", MEMORY: "Memory"}
# Precise tuple-index overloads up to this rank (2 + 4 + 8 signatures); higher
# ranks keep the all-integer form and the general fallback.
_MAX_TUPLE_RANK = 3


@dataclass
class _Member:
    name: str
    hint: str
    attribute: bool


@dataclass
class _Class:
    name: str
    base: str
    doc: str
    members: list[_Member] = field(default_factory=list)
    # modify() overloads, each a parameter list: ``(value, mask, /)`` and, when the
    # register has writable fields, ``(*, field=...)`` typed by field name.
    modify: list[str] | None = None
    write_fields: str | None = None
    # Closed keyword lists narrow the runtime's **fields: an intentional, ignored override.
    narrows: bool = False
    dtype: str | None = None  # NumPy scalar type of read() and memory slices
    element: str = ""  # arrays: element class
    sub: str = ""  # arrays: result of one integer index
    tuples: list[tuple[str, str]] = field(default_factory=list)

    @property
    def getitem(self) -> list[tuple[str, str]]:
        """``__getitem__`` overloads as (key annotation, result), narrowest first."""
        named = [
            (f"Literal[{member.name!r}]", member.hint) for member in self.members if not member.attribute
        ]
        if self.base == "NodeArray":
            index = "SupportsIndex | tuple[SupportsIndex | slice | EllipsisType, ...]"
            return [
                *named,
                ("str", "NodeArray"),
                ("slice | EllipsisType", self.name),
                ("SupportsIndex", self.sub),
                *self.tuples,
                (index, f"{self.element} | NodeArray"),
            ]
        if self.base == "Memory":
            return [
                *named,
                ("str", "Node | NodeArray"),
                ("slice", f"NDArray[{self.dtype}]"),
                ("SupportsIndex", "int"),
            ]
        return [*named, ("str", "Node | NodeArray")] if named else []

    @property
    def ignore_getitem(self) -> bool:
        """Narrower overloads ahead of an overloaded base's: valid for pyrefly, flagged by mypy and pyright."""
        return self.base == "NodeArray" or (self.base == "Memory" and len(self.getitem) > 3)


@dataclass
class _Enum:
    name: str
    rdl_name: str
    values: dict[str, int]

    @property
    def members(self) -> list[tuple[str, int]]:
        """Members both an enum class body and ``IntEnum(name, members)`` accept.

        Keywords, ``_private``/``_sunder_`` names and ``mro`` are left out; the
        field value still compares equal to its integer.
        """
        return [
            (name, value)
            for name, value in self.values.items()
            if _plain(name) and name[0] != "_" and name != "mro"
        ]


def _identifier(text: str) -> str:
    """The native exporter's naming rules, imported on use: loading a database needs no compiler."""
    from .._node_model import _sanitize_identifier

    return _sanitize_identifier(text)


def _plain(name: str) -> bool:
    """Usable as a Python attribute or parameter name inside a class body."""
    return name.isidentifier() and not keyword.iskeyword(name) and not name.startswith("__")


def _free(name: str, taken: set[str]) -> str:
    while name in taken:
        name += "_"
    return name


def _uint(width: int) -> str:
    return next((f"np.uint{bits}" for bits in (8, 16, 32, 64) if width <= bits), "np.object_")


class _StubModel:
    """Classes of one database, named after the first instance path of each type."""

    def __init__(self, database: RegisterDatabase) -> None:
        self.db = database
        strings = database.strings
        self.used = set(_MODULE_NAMES) | {strings[i] for i in set(database.edges["name"].tolist())}
        self.type_class: dict[int, str] = {}
        self.type_path: dict[int, str] = {}
        # Navigation to the first instance of each type: (name, array rank) steps.
        self.steps: dict[int, tuple[tuple[str, int], ...]] = {}
        self.array_steps: tuple[tuple[str, int], ...] = ()
        self.shadowed: dict[str, frozenset[str]] = {}
        self.arrays: dict[tuple[int | None, int, str | None], str] = {}
        self.pending: list[tuple[int | None, int, str | None]] = []
        self.enums: dict[tuple[str, tuple[tuple[str, int], ...]], _Enum] = {}
        order = self._name_types()
        self.classes = [self._type_class(type_id) for type_id in order]
        while self.pending:  # arrays named by members and by projections of other arrays
            self.classes.append(self._array_class(*self.pending.pop(0)))

    @property
    def root(self) -> str:
        return self.type_class[self.db.root_type]

    def _unique(self, name: str) -> str:
        candidate, suffix = name, 2
        while candidate in self.used:
            candidate, suffix = f"{name}_{suffix}", suffix + 1
        self.used.add(candidate)
        return candidate

    def _name_types(self) -> list[int]:
        """Depth-first, visiting each type once: O(types + edges), not O(paths).

        Fields are typed as the runtime ``Field``; only addressable types get classes.
        """
        db, order = self.db, []
        stack: list[tuple[int, str, tuple[tuple[str, int], ...]]] = [(db.root_type, db.name, ())]
        while stack:
            type_id, path, steps = stack.pop()
            if type_id in self.type_class:
                continue
            self.type_class[type_id] = self._unique(f"{_identifier(path.replace('.', '__'))}_t")
            self.type_path[type_id], self.steps[type_id] = path, steps
            order.append(type_id)
            if int(db.types[type_id]["kind"]) == REGISTER:
                continue
            children = []
            for edge in db.child_rows(type_id):
                name, rank = db.strings[int(edge["name"])], int(edge["ndim"])
                if rank and not self.array_steps:
                    self.array_steps = (*steps, (name, 0))
                children.append((int(edge["type"]), f"{path}.{name}", (*steps, (name, rank))))
            stack.extend(reversed(children))
        return order

    def _shadow(self, base: str, steps: tuple[tuple[str, int], ...]) -> frozenset[str]:
        """Names a proxy resolves itself (API, attributes) before falling back to its children."""
        if base not in self.shadowed:
            node: Node | NodeArray = create(self.db)
            for name, rank in steps:
                node = cast(Node, node)[name]
                if rank:
                    node = cast(NodeArray, node)[(0,) * rank]
            self.shadowed[base] = frozenset(dir(type(node))) | frozenset(getattr(node, "__dict__", ()))
        return self.shadowed[base]

    def _member(self, name: str, hint: str, shadowed: frozenset[str]) -> _Member:
        attribute = _plain(name) and name not in shadowed and name not in _ANNOTATION_NAMES
        return _Member(name, hint, attribute)

    def _doc(self, text: str, description: str | None = None) -> str:
        return repr(f"{text}\n\n{description}" if description else text)

    def _type_class(self, type_id: int) -> _Class:
        db = self.db
        kind, path = int(db.types[type_id]["kind"]), self.type_path[type_id]
        base = _BASES[kind]
        word = "Container" if kind == CONTAINER else base
        description = db.type_metadata[type_id]["description"]
        cls = _Class(self.type_class[type_id], base, self._doc(f"{word} type of ``{path}``.", description))
        shadowed = self._shadow(base, self.steps[type_id])
        for edge in db.child_rows(type_id):
            name, child, rank = db.strings[int(edge["name"])], int(edge["type"]), int(edge["ndim"])
            if kind == REGISTER:
                hint = "Field"
                if "encode" in db.type_metadata[child]:
                    self._enum(db.type_metadata[child])  # readable-only fields decode too
            elif rank:
                hint = self._array(child, rank)
            else:
                hint = self.type_class[child]
            cls.members.append(self._member(name, hint, shadowed))
        if kind == REGISTER:
            cls.modify, cls.write_fields, cls.narrows = self._keywords(type_id, "int")
        elif kind == MEMORY:
            cls.dtype = _uint(int(db.types[type_id]["width"]))
        return cls

    def _array(self, element: int | None, rank: int, dtype: str | None = None) -> str:
        """Name the rank-``rank`` array class of ``element`` and the lower ranks it indexes to.

        ``element`` None stands for projected fields, whose class depends only on
        rank and the dtype ``read()`` returns.
        """
        if (element, rank, dtype) not in self.arrays:
            if element is None:
                stem = f"{cast(str, dtype).removeprefix('np.').rstrip('_')}_field"
            else:
                stem = self.type_class[element].removesuffix("_t")
            for level in range(1, rank + 1):
                if (element, level, dtype) not in self.arrays:
                    self.arrays[element, level, dtype] = self._unique(f"{stem}_array{level}_t")
                    self.pending.append((element, level, dtype))
        return self.arrays[element, rank, dtype]

    def _array_class(self, element: int | None, rank: int, key: str | None) -> _Class:
        """``key`` is the dtype part of the class key, set for projected fields only."""
        db = self.db
        if element is None:
            kind, item, dtype = FIELD, "Field", key
        else:
            kind, item = int(db.types[element]["kind"]), self.type_class[element]
            dtype = _uint(int(db.types[element]["width"])) if kind == REGISTER else None
        doc = f"Rank-{rank} array of ``{item}``" + (f"; read() returns {dtype}." if dtype else ".")
        sub = item if rank == 1 else self.arrays[element, rank - 1, key]
        cls = _Class(
            self.arrays[element, rank, key], "NodeArray", self._doc(doc), dtype=dtype, element=item, sub=sub
        )
        for length in range(1, rank + 1) if rank <= _MAX_TUPLE_RANK else ():
            for slices in product((False, True), repeat=length):
                index = ", ".join("slice" if is_slice else "SupportsIndex" for is_slice in slices)
                result_rank = sum(slices) + rank - length
                result = self.arrays[element, result_rank, key] if result_rank else item
                cls.tuples.append((f"tuple[{index}]", result))
        if rank > _MAX_TUPLE_RANK:
            cls.tuples.append((f"tuple[{', '.join(['SupportsIndex'] * rank)}]", item))
        if element is None:
            return cls
        # read()/modify() are declared below whatever the runtime class already defines.
        shadowed = self._shadow("NodeArray", self.array_steps) | {"read", "modify"}
        for edge in db.child_rows(element):
            child = int(edge["type"])
            if kind == REGISTER:
                single_bit = int(db.types[child]["width"]) == 1
                hint = self._array(None, rank, "np.bool_" if single_bit else dtype)
            else:
                hint = self._array(child, rank + int(edge["ndim"]))
            cls.members.append(self._member(db.strings[int(edge["name"])], hint, shadowed))
        if kind == REGISTER:
            cls.modify, _, cls.narrows = self._keywords(element, "ArrayLike")
        return cls

    def _keywords(self, register: int, value: str) -> tuple[list[str], str, bool]:
        """``modify`` overloads and ``write_fields`` parameters: writable fields as keyword names.

        ``Register.modify`` takes either both of ``(value, mask)`` positionally or
        field keywords, never a mix and never one positional argument, so the two
        forms are separate overloads; a register without writable fields has only
        the positional one.

        Read-only fields are left out, so passing one is a type error just as it is
        an AccessError at runtime. Fields whose names cannot be parameters keep the
        call open through ``**fields``. The flag tells whether the list is closed.
        """
        db, keywords, taken, open_ = self.db, [], set(), False
        for edge in db.child_rows(register):
            field_type = int(edge["type"])
            if not int(db.types[field_type]["access"]) & WRITE:
                continue
            name = db.strings[int(edge["name"])]
            if not _plain(name):
                open_ = True
                continue
            hint = value
            if value == "int" and "encode" in db.type_metadata[field_type]:
                hint = f"{self._enum(db.type_metadata[field_type])} | int"
            keywords.append(f"{name}: {hint} = ...")
            taken.add(name)
        this, number, mask, rest = (_free(name, taken) for name in ("self", "value", "mask", "fields"))
        named = ["*", *keywords] if keywords else []
        extra = [f"**{rest}: {value}"] if open_ else []
        by_keyword = ", ".join([this, "/", *named, *extra])
        modify = [", ".join([this, f"{number}: {value}", f"{mask}: {value}", "/"])]
        if named or extra:
            modify.append(by_keyword)
        return modify, by_keyword, not open_

    def _enum(self, metadata: dict) -> str:
        values: dict[str, int] = metadata["encode"]
        key = metadata["enum_name"], tuple(values.items())
        if key not in self.enums:
            name = self._unique(_identifier(metadata["enum_name"]))
            self.enums[key] = _Enum(name, metadata["enum_name"], values)
        return self.enums[key].name


def _module_path(database: RegisterDatabase, path: str | Path, soc_name: str | None) -> tuple[Path, Path]:
    """The database file (as for :meth:`RegisterDatabase.save`) and the typed module beside it."""
    path = Path(path)
    if path.suffix != ".npz":
        path = path / "registers.npz"
    return path, path.with_name(f"{_identifier(soc_name or database.name)}.py")


def write_typed_module(database: RegisterDatabase, path: str | Path, *, soc_name: str | None = None) -> Path:
    """Write the typed loader ``<soc_name>.py`` and its stub ``<soc_name>.pyi``.

    ``path`` is the saved database file or its directory, as for
    :meth:`RegisterDatabase.save`; the module loads that file from beside itself.
    ``soc_name`` defaults to the root node's name. Returns the ``.py`` path.
    With the directory on the import path, ``soc = <soc_name>.load(master=...)``
    is typed down to every register, field, memory and array.
    """
    from jinja2 import Environment, PackageLoader

    path, target = _module_path(database, path, soc_name)
    model = _StubModel(database)
    env = Environment(
        loader=PackageLoader("peakrdl_pybind11", "templates"),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.filters["python_string"] = repr
    context = {
        "database_name": database.name,
        "database_file": path.name,
        "module": target.stem,
        "root": model.root,
        "classes": model.classes,
        "enums": list(model.enums.values()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix, template in ((".py", "datadriven_module.py.jinja"), (".pyi", "datadriven_module.pyi.jinja")):
        text = env.get_template(template).render(context)
        target.with_suffix(suffix).write_text(text, encoding="utf-8")
    return target


def _remove_typed_module(database: RegisterDatabase, path: str | Path, soc_name: str | None) -> None:
    """Delete the typed loader and stub an earlier export left beside the database.

    Each file is checked on its own and removed only when it carries the
    generated docstring, so a user's own ``.py`` or ``.pyi`` of the same name
    in a reused output directory stays, even beside a generated partner.
    """
    _, target = _module_path(database, path, soc_name)
    for file in (target, target.with_suffix(".pyi")):
        if _generated(file):
            file.unlink()


def _generated(file: Path) -> bool:
    """Whether ``file`` exists and opens with the generated docstring."""
    try:
        with file.open("rb") as stream:
            return b"(generated by PeakRDL-pybind11)" in stream.read(4096)
    except OSError:
        return False
