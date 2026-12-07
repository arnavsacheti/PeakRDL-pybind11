# Benchmark Implementation Summary

This document summarizes the comprehensive benchmarking infrastructure added to PeakRDL-pybind11 in #12 (October 2025). The timings below were re-measured on December 6, 2026 on an Apple M3 Max (CPython 3.13.2) at main 53df797 with #149 and #150 merged; [RESULTS.md](RESULTS.md) has the full tables.

## Overview

Added complete benchmarking suite to measure and track performance of:
1. RDL to pybind11 export process
2. Distribution file generation (tar + wheel)
3. Memory usage during export
4. Scalability with increasing register counts

## Files Added

### Test Files
- `benchmarks/rdl_files/simple.rdl` - 3 registers (baseline)
- `benchmarks/rdl_files/medium.rdl` - 16 registers across 4 peripherals
- `benchmarks/rdl_files/large.rdl` - 83 registers across 16 peripherals

### Core Implementation
- `benchmarks/test_benchmarks.py` - Main benchmark test suite (15 tests)
  - TestExportBenchmarks (5 tests)
  - TestBuildBenchmarks (6 tests, marked slow)
  - TestMemoryBenchmarks (1 test)
  - TestScalabilityBenchmarks (3 tests)

### Tools & Scripts
- `benchmarks/run_benchmarks.py` - CLI tool for running common scenarios
- `benchmarks/pytest.ini` - Pytest configuration for benchmarks
- `benchmarks/__init__.py` - Package initialization

### Documentation
- `benchmarks/README.md` - Complete benchmark documentation
- `benchmarks/QUICKSTART.md` - Quick start guide
- `benchmarks/RESULTS.md` - Results interpretation guide
- `benchmarks/REAL_WORLD_SOURCES.md` - Real-world RDL sources
  - OpenTitan reference
  - CERN/OHWR projects
  - Renode platform definitions
  - PULP platform
  - CHIPS Alliance
  - LiteX SoC builder

### CI/CD Integration
- `.github/workflows/benchmark.yml` - Automated benchmark workflow
  - Runs on PR with code changes
  - Weekly scheduled runs
  - Manual trigger support

### Configuration Updates
- `pyproject.toml` - Added benchmark dependency groups
  - `benchmark`: Core benchmarking dependencies
  - `build-bench`: Full benchmarking with build tools
- `.gitignore` - Exclude benchmark artifacts
- `README.md` - Added benchmark section

## Benchmark Categories

### 1. Export Benchmarks (Fast)
Measure RDL → pybind11 conversion time:
- Simple RDL (3 registers): ~82ms
- Medium RDL (16 registers): ~108ms
- Large RDL (83 registers): ~201ms
- Large with splitting: ~236ms
- Large with hierarchical split: ~253ms

### 2. Build Benchmarks (Slow)
Measure distribution file generation:
- Source distribution (sdist): ~2.1s
- Wheel distribution: 6.8-9.5s (includes C++ compilation)

**Note**: Marked as `slow`, skipped by default

### 3. Memory Benchmarks
Track peak memory usage:
- Large export: ~7 MiB peak traced allocation (tracemalloc)

### 4. Scalability Benchmarks
Measure performance vs register count:
- 10 registers: ~147ms
- 50 registers: ~274ms
- 100 registers: ~395ms

**Finding**: About 2.8ms per additional register in this series, where every register has its own type

## Usage Examples

### Quick Start
```bash
# Fast export benchmarks only (~50s)
python benchmarks/run_benchmarks.py fast

# All benchmarks including builds (~8 min)
python benchmarks/run_benchmarks.py all
```

### Specific Categories
```bash
# Export performance
python benchmarks/run_benchmarks.py export

# Scalability testing
python benchmarks/run_benchmarks.py scaling

# Memory profiling
python benchmarks/run_benchmarks.py memory
```

### Advanced Usage
```bash
# Save baseline for comparison
pytest benchmarks/ --benchmark-only --benchmark-save=baseline

# Compare with baseline
pytest benchmarks/ --benchmark-only --benchmark-compare=0001

# Generate visualization
pytest benchmarks/ --benchmark-only --benchmark-histogram=histogram
```

## Key Findings

### Performance Characteristics
1. **Export time** grows with distinct register types and fields: 2.4-4.2ms per register for the 83- and 288-register maps
2. **Split bindings** add 15-26% export time but shorten builds of maps with many register types
3. **Memory usage is modest** (~7 MiB traced for the large map)
4. **Build time benefits** from split bindings (up to 3.0x faster for the realistic MCU at `-j 14`)

### Real-World Performance
| Design | Registers | Export | Build (wheel) |
|--------|-----------|--------|---------------|
| `simple.rdl` | 3 | 82ms | 6.8s |
| `medium.rdl` | 16 | 108ms | 9.0s |
| `large.rdl` | 83 | 201ms | 9.5s |
| `realistic_mcu.rdl` | 288 | 1.2s | 31.8s |

### Optimization Recommendations
- **Small projects**: No optimization needed
- **Medium projects**: Consider `--split-by-hierarchy`
- **Large projects**: Split register types into files of similar size (`--split-bindings 30` gave the shortest `realistic_mcu.rdl` build: 13.1s against 41.8s for one file)

## CI/CD Integration

### GitHub Actions Workflow
- **Triggers**: PR with benchmark/code changes, weekly, manual
- **Runs**: Fast benchmarks (export, scaling, memory), then the native and data-backend scaling gates (`benchmarks/scaling.py --check`)
- **Artifacts**: Benchmark results saved for 30 days
- **Duration**: 4-6 minutes per run (pull-request runs in December 2026)

### Comparison with Baseline
Optional integration with `benchmark-action/github-action-benchmark`
for tracking performance over time.

## Testing Coverage

### What's Tested
✅ RDL compilation and export
✅ Different complexity levels (3, 16, 83, 288 registers)
✅ Split binding configurations
✅ Hierarchical splitting
✅ Memory usage
✅ Scalability (10, 50, 100 registers)
✅ Distribution builds (optional)

### What's Not Tested (Out of Scope)
- Actual C++ compilation speed (build benchmarks measure this)
- Runtime performance of generated modules
- Integration with specific hardware backends

## Dependencies

### Required
- `pytest-benchmark >= 5.1.0`

### Optional (for build benchmarks)
- `build >= 1.0.0` - Python build tools
- CMake 3.15+ - Build system
- C++11 compiler - For C++ compilation

### Installation
```bash
# Basic benchmarks
pip install pytest-benchmark

# Full benchmarks
pip install pytest-benchmark build
```

## Real-World Test Cases

Documentation includes references to:
- **OpenTitan**: Open-source silicon root of trust (50-200+ registers per IP)
- **PULP Platform**: RISC-V processors and SoCs
- **CERN/OHWR**: Various hardware IP cores
- **Renode**: Platform simulation framework
- **CHIPS Alliance**: Open-source hardware projects
- **LiteX**: SoC builder with auto-generated registers

Users can add their own RDL files for project-specific benchmarking.

## Maintenance

### Adding New Benchmarks
1. Create RDL file in `benchmarks/rdl_files/`
2. Add test method in `test_benchmarks.py`
3. Document in appropriate category
4. Mark as `slow` if it requires builds

### Updating Documentation
- `README.md` - General overview and usage
- `QUICKSTART.md` - Getting started guide
- `RESULTS.md` - Interpreting results
- `REAL_WORLD_SOURCES.md` - RDL file sources

## Quality Assurance

### All Tests Passing
- ✅ 12 existing tests pass
- ✅ 9 fast benchmarks pass
- ✅ 6 slow benchmarks defined
- ✅ CodeQL security scan: 0 issues

### Documentation Complete
- ✅ 4 markdown docs
- ✅ Inline code documentation
- ✅ Usage examples
- ✅ CI/CD integration guide

## Impact

### Benefits
1. **Performance visibility**: Track export/build performance
2. **Regression detection**: Catch performance degradations
3. **Optimization guidance**: Data-driven optimization decisions
4. **Scalability validation**: Verify linear scaling claims
5. **Real-world validation**: Framework for testing with production RDL

### Future Enhancements
- Add OpenTitan/PULP RDL examples
- Benchmark with 1000+ register designs
- Track historical performance trends
- Add compilation time benchmarks per split chunk
- Memory profiling for very large designs

## Success Metrics

- ✅ Fast benchmarks run in < 20s (at introduction; about 50s on an Apple M3 Max in December 2026)
- ✅ All tests pass on first run
- ✅ Clear, comprehensive documentation
- ✅ CI integration working
- ✅ No security vulnerabilities
- ✅ Minimal code changes to core (zero)
- ✅ Easy to use (`run_benchmarks.py`)

## Conclusion

Comprehensive benchmarking infrastructure successfully implemented:
- 15 benchmark tests across 4 categories
- 3 complexity levels of test RDL files
- Complete documentation suite
- CI/CD integration
- Zero impact on existing functionality
- Ready for real-world usage and extension

The benchmarking suite provides valuable insights into PeakRDL-pybind11's
performance characteristics and will help guide future optimization efforts.
