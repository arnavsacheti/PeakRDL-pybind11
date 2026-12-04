"""Master-shaped fallbacks for the opt-in native middleware API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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
