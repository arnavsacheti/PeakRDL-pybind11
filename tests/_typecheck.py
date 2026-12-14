"""Type-check generated stubs plus sample usage with pyrefly (pinned in the ``test`` group).

Tests write a sample module that uses ``typing_extensions.assert_type`` and
deliberate mistakes, then compare the reported ``(file, line, code)`` errors.
Pyrefly runs in single-file mode against this interpreter's site-packages, so
the installed ``peakrdl_pybind11`` and NumPy stubs resolve. ``--preset default``
matters: without a config file pyrefly falls back to its ``basic`` preset, which
skips argument-type, assignment and override checks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple


class TypeCheckError(NamedTuple):
    file: str
    line: int
    code: str
    message: str


def pyrefly_errors(files: Sequence[Path], *, search_path: Sequence[Path] = ()) -> list[TypeCheckError]:
    """Return pyrefly's errors (not notes) for ``files``, sorted by file name and line."""
    command = [
        sys.executable,
        "-m",
        "pyrefly",
        "check",
        "--output-format",
        "json",
        "--summary=none",
        "--preset",
        "default",
        "--python-interpreter-path",
        sys.executable,
        "--python-version",
        "3.12",
    ]
    for path in search_path:
        command += ["--search-path", str(path)]
    command += [str(path) for path in files]
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"pyrefly did not report JSON (exit {result.returncode}):\n{result.stderr}") from None
    return sorted(
        TypeCheckError(Path(error["path"]).name, error["line"], error["name"], error["description"])
        for error in report["errors"]
        if error["severity"] == "error"
    )
