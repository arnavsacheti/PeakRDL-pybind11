# Benchmarking Quick Start Guide

This guide helps you get started with benchmarking PeakRDL-pybind11.

## Installation

Install benchmark dependencies:

```bash
# Basic benchmarks (export only)
pip install pytest-benchmark

# Full benchmarks (including build tests)
pip install pytest-benchmark build
```

Or use the dependency groups:

```bash
# For export benchmarks
uv pip install --group benchmark

# For all benchmarks including build tests
uv pip install --group build-bench
```

## Quick Start

### 1. Run Fast Benchmarks (Recommended)

Run only the fast export benchmarks:

```bash
python benchmarks/run_benchmarks.py fast
```

This takes about 50 seconds on an Apple M3 Max and measures export performance.

### 2. Run All Export Benchmarks

```bash
python benchmarks/run_benchmarks.py export
```

### 3. Run Scalability Tests

See how performance scales with register count:

```bash
python benchmarks/run_benchmarks.py scaling
```

### 4. Run Everything

To run all benchmarks (may take several minutes):

```bash
python benchmarks/run_benchmarks.py all
```

## Understanding Results

After running benchmarks, you'll see output like:

```
Name (time in ms)              Min      Max     Mean  StdDev  Rounds
-----------------------------------------------------------------
test_export_simple_rdl     77.45    86.63   81.94    2.99      13
test_export_medium_rdl    102.97   115.65  108.44    4.49      10
test_export_large_rdl     192.18   208.91  201.25    6.50       6
```

**Key Metrics**:
- **Min**: Fastest run (best case)
- **Mean**: Average time (most important)
- **Max**: Slowest run (worst case)
- **StdDev**: Variability (lower is better)

## Common Commands

### Save Results for Later Comparison

```bash
pytest benchmarks/ --benchmark-only --benchmark-save=my-baseline
```

### Compare with Previous Results

```bash
pytest benchmarks/ --benchmark-only --benchmark-compare=0001
```

### Generate Histogram

```bash
pytest benchmarks/ --benchmark-only --benchmark-histogram=histogram
```

This creates `histogram.svg` with visual results.

### Run Specific Benchmark

```bash
# Just the simple export test
pytest benchmarks/test_benchmarks.py::TestExportBenchmarks::test_export_simple_rdl --benchmark-only

# All export tests
pytest benchmarks/test_benchmarks.py::TestExportBenchmarks --benchmark-only
```

## Benchmark Categories

- **Export**: RDL → pybind11 conversion time
- **Scaling**: Performance vs. register count
- **Memory**: Peak memory usage
- **Build** (slow): Distribution file build time

## Skip Slow Tests

Build benchmarks are marked as `slow` because they compile C++:

```bash
# Skip build benchmarks
pytest benchmarks/ --benchmark-only -m "not slow"

# Or use the fast command
python benchmarks/run_benchmarks.py fast
```

## Measured Performance

Measured on an Apple M3 Max (14 cores, CPython 3.13.2) on December 6, 2026. Export time is the pytest-benchmark mean of SystemRDL compile, elaboration and export; build time is the mean `python -m build --wheel` time, including the isolated build environment (`large.rdl` is built with `split_bindings=10`, as in the benchmark fixture; `realistic_mcu.rdl` is the mean of three manual builds of the default export).

| Design | Registers | Export Time | Build Time |
|--------|-----------|-------------|------------|
| `simple.rdl` | 3 | 82 ms | 6.8 s |
| `medium.rdl` | 16 | 108 ms | 9.0 s |
| `large.rdl` | 83 | 201 ms | 9.5 s |
| `realistic_mcu.rdl` | 288 | 1.2 s | 31.8 s |

If your results differ significantly, check:
- System load (close other applications)
- CPU/RAM availability
- Compiler optimization settings

## Troubleshooting

### "pytest-benchmark not found"

```bash
pip install pytest-benchmark
```

### Build benchmarks fail

Build benchmarks require:
- CMake 3.15+
- C++11 compiler (gcc, clang, or MSVC)
- pybind11

Skip them with `-m "not slow"` if not needed.

### Results vary widely

- Close other applications
- Run multiple times: benchmarks automatically average
- Use `--benchmark-disable-gc` to reduce variability

## Advanced Usage

### Calibrate for Your System

```bash
pytest benchmarks/ --benchmark-only --benchmark-calibration-precision=100
```

### Minimum/Maximum Rounds

```bash
# More rounds for accuracy (slower)
pytest benchmarks/ --benchmark-only --benchmark-min-rounds=10

# Fewer rounds for speed
pytest benchmarks/ --benchmark-only --benchmark-min-rounds=3
```

### JSON Output

```bash
pytest benchmarks/ --benchmark-only --benchmark-json=results.json
```

Parse with tools or share with team.

## CI/CD Integration

The GitHub Actions workflow automatically runs benchmarks on:
- Pull requests that modify benchmarks or core code
- Weekly (Sunday 00:00 UTC)
- Manual trigger

View results in Actions tab.

## Next Steps

- Read [benchmarks/README.md](README.md) for detailed docs
- See [benchmarks/RESULTS.md](RESULTS.md) for result interpretation
- Check [benchmarks/REAL_WORLD_SOURCES.md](REAL_WORLD_SOURCES.md) for RDL examples

## Getting Help

If you have questions or issues:

1. Check [benchmarks/README.md](README.md) for detailed information
2. Review [pytest-benchmark docs](https://pytest-benchmark.readthedocs.io/)
3. Open an issue with benchmark results and system info
