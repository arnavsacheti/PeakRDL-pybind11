"""Opt-in native middleware, with the existing Python masters as fallback.

Only construction, metadata attachment and event inspection run in Python.
The methods inherited from the extension are deliberately not overridden.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from types import TracebackType
from typing import Any

from ._middleware import AttachMixin, PythonSimMaster
from ._side_effect_model import build_models_for_soc
from .mock import MockMaster
from .recording_replay import RecordingMaster, ReplayMaster

try:
    _extension: Any = import_module("peakrdl_pybind11._native")
    # The source directory is a namespace package when no binary is present.
    if not hasattr(_extension, "NativeRecordingMaster"):
        _extension = None
except ImportError:
    _extension = None


def native_available() -> bool:
    """Whether this installation contains the optional native extension."""
    return _extension is not None


if _extension is None:
    NativeMockMaster = MockMaster
    NativeSimMaster = PythonSimMaster

    class NativeRecordingMaster(AttachMixin, RecordingMaster):
        """Python fallback for the opt-in recorder."""

    class NativeReplayMaster(ReplayMaster):
        """Python fallback accepting either a recorder or event sequence."""

        def __init__(self, events: Any, strict: bool = True) -> None:
            super().__init__(getattr(events, "events", events), strict=strict)
else:
    NativeMockMaster = _extension.NativeMockMaster

    class NativeRecordingMaster(AttachMixin, _extension.NativeRecordingMaster):
        """In-memory native recorder. Use RecordingMaster for streaming files.

        ``events`` materializes a detached list. Pass the recorder itself to
        NativeReplayMaster to copy the C++ log without creating Python events.
        """

        save = RecordingMaster.save

        def __enter__(self) -> NativeRecordingMaster:
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> None:
            self.close()

        def close(self) -> None:
            """No streaming file is held by the in-memory recorder."""

    class NativeReplayMaster(_extension.NativeReplayMaster):
        """Native strict/loose replay of a recorder or Python event sequence."""

        @classmethod
        def from_file(cls, path: str | Path, strict: bool = True) -> NativeReplayMaster:
            return cls(ReplayMaster.from_file(path, strict=strict).events, strict=strict)

    class NativeSimMaster(AttachMixin, _extension.NativeSimMaster):
        """Native side effects over an inner master; metadata is compiled once."""

        def __init__(
            self, inner: Any = None, *, state: Mapping[int, int] | None = None, soc: Any = None
        ) -> None:
            super().__init__(NativeMockMaster() if inner is None else inner)
            if state is not None:
                for address, value in state.items():
                    self.inner.write(address, value, 8)
            if soc is not None:
                self.attach_soc(soc)

        def attach_soc(self, soc: Any) -> None:
            super().attach_soc(soc)
            models = build_models_for_soc(soc)
            self._set_models(
                {
                    address: [(f.lsb, f.width, f.on_read, f.on_write, f.singlepulse) for f in model.fields]
                    for address, model in models.items()
                }
            )


__all__ = [
    "NativeMockMaster",
    "NativeRecordingMaster",
    "NativeReplayMaster",
    "NativeSimMaster",
    "native_available",
]
