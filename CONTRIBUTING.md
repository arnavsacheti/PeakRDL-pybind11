# Contributing to PeakRDL-pybind11

Thank you for your interest in contributing to PeakRDL-pybind11!

## Development Setup

1. Clone the repository:
```bash
git clone https://github.com/arnavsacheti/PeakRDL-pybind11.git
cd PeakRDL-pybind11
```

2. Install dependencies using uv:
```bash
# Install uv if you don't have it
pip install uv

# Install the package in development mode
uv pip install -e .

# Install development dependencies
uv pip install -e ".[cli]" --group test --group tools
```

## Running Tests

Run the test suite:
```bash
pytest tests/
```

Run tests with coverage:
```bash
pytest --cov=peakrdl_pybind11 tests/
```

## Code Style

This project follows PEP 8 style guidelines. Use ruff for linting and formatting, with the same commands CI runs:
```bash
# Format code (also formats the README's Python blocks)
ruff format .

# Lint code
ruff check .

# Type checking
pyrefly check src/
```

## Architecture

The tool is a pipeline: **elaborate RDL -> collect -> render templates -> write files**. Everything else is a
runtime library the generated code imports.

```
systemrdl RootNode
   |
   |  exporter.py: Pybind11Exporter.export()
   |    _collect_nodes()  walks the tree once into a `Nodes` dict (shape: _node_model.py)
   |    templates/*.jinja render descriptors.hpp, bindings*.cpp, runtime.py, stubs.pyi, schema.json
   v
generated package  --cmake/pip-->  native module  +  python runtime (peakrdl_pybind11.runtime.*)

   or, with --backend data (no compiler):
   datadriven/database.py  builds a compact numpy database  ->  registers.npz
   datadriven/runtime.py   loads it into lazy proxies
```

Where things live (`src/peakrdl_pybind11/`):

| Path | Purpose | Touch it when |
|---|---|---|
| `exporter.py`, `_node_model.py` | orchestration + the collected-data model | changing what gets generated |
| `pybind11_udps.rdl` | UDP declarations CLI users pass before their RDL; mirrors `_KNOWN_UDPS` in `exporter.py` | adding a UDP |
| `templates/` | all generated C++/Python/stub text | changing generated output shape |
| `output_config.py`, `cli/`, `__peakrdl__.py` | `peakrdl pybind11` flags, profiles, backend auto-selection | adding an option |
| `runtime/` | optional per-feature helpers (arrays, snapshots, interrupts, widgets, routing, ...) imported by generated code | changing user-visible behaviour of a feature |
| `masters/` | bus transports (Mock, OpenOCD, SSH, mmap, record/replay) and the `Native*` middleware wrappers | adding a transport |
| `_native/` | optional prebuilt middleware extension (recording, replay, simulation, caching), built once at install, never per chip | native middleware |
| `datadriven/` | build-free backend for very large maps | scaling work |
| `signoff/` | derived reset/access-policy suites and evidence reports | signoff features |
| `exporter_plugins/` | post-export hooks (feature detection -> schema) | extending the schema |

Conventions (kept in line with the other PeakRDL projects):

- Prefer small, focused modules; one class or one concern per file. `exporter.py` orchestrates; it does not hold data tables.
- Functions do one thing and are named for it. Split a function that needs a comment per paragraph;
  `radon cc src -n D` lists the functions over that bar.
- Comments explain *why* (an invariant, a systemrdl quirk), not project history. Keep issue numbers in commits, not code.
- Generated output is a contract: refactors must keep it byte-identical. Quick check: export a handful of RDLs from
  `tests/` and `benchmarks/rdl_files/` with the old and new tree and compare file hashes.
- README Python blocks run in CI (`tests/test_readme_examples.py`) against a freshly built module. Keep them on the
  real API. Precede a block with `<!-- readme-test: skip REASON -->` (or `xfail` while it waits on a fix) only
  when the text around it labels it a design target.
- Performance work is measured, not assumed: `python benchmarks/scaling.py --check` gates same-run ratios.

Debugging tips: inspect the generated package first (`out/<soc>/__init__.py`, `*_descriptors.hpp`, `schema.json`);
`Pybind11Exporter()._collect_nodes(root.top)` returns exactly what the templates see; the data backend can be
loaded in a REPL with `datadriven.load("out", master=MockMaster())` and walked with `soc.walk()`.

## Adding a New Master Backend

To add a new Master backend:

1. Create a new file in `src/peakrdl_pybind11/masters/` (e.g., `mymaster.py`)
2. Implement a class inheriting from `MasterBase`
3. Implement the `read()` and `write()` methods
4. Import it in `src/peakrdl_pybind11/masters/__init__.py`

Example:
```python
from . import MasterBase


class MyMaster(MasterBase):
    def read(self, address: int, width: int) -> int:
        # Your implementation
        pass

    def write(self, address: int, value: int, width: int) -> None:
        # Your implementation
        pass
```

## Submitting Changes

1. Create a new branch for your feature/fix
2. Make your changes
3. Add tests for new functionality
4. Ensure all tests pass
5. Submit a pull request

## License

By contributing, you agree that your contributions will be licensed under the GPL-3.0 License.
