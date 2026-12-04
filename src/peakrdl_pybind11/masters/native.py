"""Opt-in native middleware, with the existing Python masters as fallback.

Only construction, metadata attachment and event inspection run in Python.
The methods inherited from the extension are deliberately not overridden.
"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import TracebackType
from typing import Any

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
    NativeRecordingMaster = RecordingMaster
    NativeReplayMaster = ReplayMaster
else:
    NativeMockMaster = _extension.NativeMockMaster

    class NativeRecordingMaster(_extension.NativeRecordingMaster):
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


__all__ = ["NativeMockMaster", "NativeRecordingMaster", "NativeReplayMaster", "native_available"]
