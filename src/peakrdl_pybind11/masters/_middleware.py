"""Master-shaped fallbacks for the opt-in native middleware API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..runtime.observers import Event as ObserverEvent
from ..runtime.observers import ObserverChain
from ._side_effect_model import build_models_for_soc
from .base import MasterBase
from .mock import MockMaster


class AttachMixin:
    """Metadata follows the same chain as accesses, once at attachment."""

    inner: Any

    def attach_soc(self, soc: Any) -> None:
        attach = getattr(self.inner, "attach_soc", None)
        if attach is not None:
            attach(soc)


class PythonSimMaster(AttachMixin, MasterBase):
    """The Python side-effect model over an arbitrary inner master."""

    def __init__(self, inner: Any = None, *, state: Mapping[int, int] | None = None, soc: Any = None) -> None:
        self.inner = MockMaster() if inner is None else inner
        self._models = {}
        if state is not None:
            for address, value in state.items():
                self.inner.write(address, value, 8)
        if soc is not None:
            self.attach_soc(soc)

    def attach_soc(self, soc: Any) -> None:
        super().attach_soc(soc)
        self._models = build_models_for_soc(soc)

    def read(self, address: int, width: int) -> int:
        storage = self.inner.read(address, width)
        model = self._models.get(address)
        if model is not None and model.has_read_effects:
            _, value = model.apply_read(storage)
            if value != storage:
                self.inner.write(address, value, width)
        return storage

    def write(self, address: int, value: int, width: int) -> None:
        model = self._models.get(address)
        if model is not None and model.has_write_effects:
            value = model.apply_write(self.inner.read(address, width), value)
        self.inner.write(address, value, width)


def cache_address(register: Any) -> int:
    """Validate a register object, or accept an explicitly addressed bus word."""
    if isinstance(register, int):
        return register
    from ..runtime.caching import _refuse_uncacheable, is_cacheable

    if not is_cacheable(register):
        _refuse_uncacheable(register)
    return int(register.address if hasattr(register, "address") else register.info.address)


def blocked_cache_addresses(soc: Any) -> set[int]:
    """Read policy from metadata without constructing data-backend proxies."""
    from ..datadriven.database import RegisterDatabase
    from ._side_effect_model import _iter_registers

    blocked = {address for address, model in build_models_for_soc(soc).items() if model.has_read_effects}
    database = getattr(soc, "database", None)
    if isinstance(database, RegisterDatabase):
        by_type = {
            type_id
            for type_id in range(len(database.types))
            if any(
                database.type_metadata[int(edge["type"])].get("is_volatile", False)
                for edge in database.child_rows(type_id)
            )
        }
        addresses, _, type_ids = database.register_layout()
        blocked.update(int(a) for a, t in zip(addresses, type_ids, strict=True) if int(t) in by_type)
    else:
        for register in _iter_registers(soc):
            meta = getattr(type(register), "__peakrdl_meta__", {})
            if getattr(register.info, "is_volatile", False) or any(
                field.get("is_volatile", False) for field in meta.get("field_info", {}).values()
            ):
                blocked.add(register.info.address)
    return blocked


def register_paths(soc: Any) -> dict[int, str]:
    from ..datadriven.database import RegisterDatabase
    from ._side_effect_model import _iter_registers

    if isinstance(getattr(soc, "database", None), RegisterDatabase):
        return {reg.address: reg.path for reg in soc.walk(include_mem=False)}
    return {reg.info.address: getattr(reg.info, "path", "") for reg in _iter_registers(soc)}


class PythonCachingLayer(AttachMixin, MasterBase):
    """Explicit, non-renewing cache windows with invalidation before writes."""

    def __init__(self, inner: Any, *, clock: Any = None) -> None:
        import time

        self.inner = inner
        self._clock = time.monotonic if clock is None else clock
        self._entries: dict[int, tuple[float, int, int | None]] = {}
        self._blocked: set[int] = set()

    def attach_soc(self, soc: Any) -> None:
        super().attach_soc(soc)
        self._blocked = blocked_cache_addresses(soc)
        self._entries.clear()

    def cache_for(self, register: Any, seconds: float) -> None:
        from ..runtime.errors import NotSupportedError

        address = cache_address(register)
        expiry = self._clock() + seconds  # the clock may re-attach: check policy after it
        if address in self._blocked:
            raise NotSupportedError(f"cannot cache destructive or volatile register at {address}")
        self._entries[address] = (expiry, 0, None)

    def invalidate_cache(self, register: Any = None) -> None:
        if register is None:
            self._entries.clear()
        else:
            self._entries.pop(cache_address(register), None)

    def read(self, address: int, width: int, *, raw: bool = False) -> int:
        if raw:
            return self.inner.read(address, width)
        if address not in self._entries:
            return self.inner.read(address, width)
        # The clock may invalidate or re-attach the cache: read the entry after it.
        now = self._clock()
        entry = self._entries.get(address)
        if entry is None:
            return self.inner.read(address, width)
        expiry, cached_width, value = entry
        if now >= expiry:
            del self._entries[address]
            return self.inner.read(address, width)
        if value is not None and cached_width == width:
            return value
        fresh = self.inner.read(address, width)
        if self._entries.get(address) is entry:  # only the window state this read started from
            self._entries[address] = (expiry, width, fresh)
        return fresh

    def write(self, address: int, value: int, width: int) -> None:
        self._entries.pop(address, None)
        self.inner.write(address, value, width)


class PythonObserverChain(AttachMixin, ObserverChain, MasterBase):
    """The existing ObserverChain registry presented as a stackable master."""

    def __init__(self, inner: Any, *, path_resolver: Any = None, clock: Any = None) -> None:
        import time

        ObserverChain.__init__(self)
        self.inner = inner
        self._resolver = path_resolver
        self._clock = time.monotonic if clock is None else clock
        self._paths: dict[int, str] = {}

    def attach_soc(self, soc: Any) -> None:
        super().attach_soc(soc)
        self._paths = register_paths(soc)

    def _event(self, address: int, value: int, op: Any) -> ObserverEvent:
        path = self._paths.get(address, "") if self._resolver is None else self._resolver(address, op)
        return ObserverEvent(path, address, value, op, self._clock())

    def read(self, address: int, width: int) -> int:
        value = self.inner.read(address, width)
        if self._read_hooks:
            self._dispatch_read(self._event(address, value, "read"))
        return value

    def write(self, address: int, value: int, width: int) -> None:
        self.inner.write(address, value, width)
        if self._write_hooks:
            self._dispatch_write(self._event(address, value, "write"))
