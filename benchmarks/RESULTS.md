# Benchmark Results Summary

This document contains sample benchmark results and analysis guidelines.

## System Information

Benchmarks should be run on a consistent system. Record:
- OS: Linux/macOS/Windows
- CPU: Model and core count
- RAM: Total available
- Python version
- Compiler version (for build benchmarks)

## Export Performance Benchmarks

### Measured Results (Apple M3 Max, 14 cores)

Measured on December 6, 2026 on an Apple M3 Max (macOS 27, CPython 3.13.2, pytest-benchmark 5.3.1) at main 53df797 with #149 and #150 merged, with `pytest benchmarks/test_benchmarks.py --benchmark-only`. Each time covers SystemRDL compile, elaboration and a full-profile export.

| Test Case | Min (ms) | Mean (ms) | Max (ms) | Registers | Complexity |
|-----------|----------|-----------|----------|-----------|------------|
| Simple | 77 | 82 | 87 | 3 | Baseline |
| Medium | 103 | 108 | 116 | 16 | 4 peripherals |
| Large | 192 | 201 | 209 | 83 | 16 peripherals |
| Large + Splitting | 223 | 236 | 259 | 83 | Split every 10 |
| Large + Hierarchical | 237 | 253 | 295 | 83 | Split by hierarchy |
| Realistic MCU | 1,162 | 1,205 | 1,277 | 288 | Real-world MCU |
| Realistic MCU + Splitting | 1,245 | 1,388 | 1,586 | 288 | Split every 50 |

### Observations

1. **Fixed cost**: even the 3-register map takes about 80 ms
2. **Splitting Overhead**: Split bindings add 15-26% export time here
3. **Hierarchical Impact**: Hierarchical splitting exported slightly slower than count splitting (253 vs 236 ms for the large map)

### Scalability Results

| Register Count | Mean Export Time (ms) | Time per Register (ms) |
|----------------|----------------------|------------------------|
| 3 (simple) | 82 | 27.3 |
| 10 | 147 | 14.7 |
| 16 (medium) | 108 | 6.8 |
| 50 | 274 | 5.5 |
| 83 (large) | 201 | 2.4 |
| 100 | 395 | 3.9 |
| 288 (realistic) | 1,205 | 4.2 |
| 10,000 (100 regfiles x 100, split by hierarchy; marked `slow`) | 26,526 | 2.7 |

**Conclusion**: Fixed overhead dominates small maps. Per-register cost then depends on how many distinct register types and fields a map has, not only on its register count: in the synthetic 10/50/100-register series every register has its own type, and each additional register adds about 2.8 ms.

## Memory Usage

| Test Case | Peak Memory | Notes |
|-----------|-------------|-------|
| Large Export | 7.0 MiB traced (tracemalloc); 67 MiB process RSS | Includes RDL compilation + export |

Memory usage is modest, well within typical development environments.

## Build Performance Benchmarks

**Note**: Build benchmarks are marked as `slow` and require:
- python-build
- CMake 3.15+
- C++11 compiler

### Measured Build Times (Apple M3 Max, `python -m build`)

Means of five runs each, including creation of the isolated build environment:

| Distribution Type | Simple | Medium | Large | Notes |
|-------------------|--------|--------|-------|-------|
| Source (sdist) | 2.1 s | 2.1 s | 2.1 s | Tar.gz creation |
| Wheel | 6.8 s | 9.0 s | 9.5 s | C++ compilation (large: split every 10) |

**Build Time Factors**:
1. **Distinct register types**: one C++ class and binding per structural register type
2. **CPU Cores**: More cores = faster parallel compilation of split files
3. **Split Bindings**: Speed up builds of maps with many register types
4. **Optimization Level**: -O1 (default) vs -O3 affects compile time

### Compilation Optimization Impact

Clean CMake Release builds of `realistic_mcu.rdl` (288 registers, 117 register types) at `-j 14`, medians of three:
- **No split** (one bindings file): 41.8 s
- **Split by count** (default, 100 types per file; 3 files): 28.9 s (1.4x faster)
- **Split by count** (30 types per file; 5 files): 13.1 s (3.2x faster)
- **Split by hierarchy** (14 files): 14.1 s (3.0x faster)

Splitting does not change the build of a map with a single register type (flat 1,024 registers: 6.3-6.5 s in every mode). See [COMPILATION_OPTIMIZATIONS.md](../COMPILATION_OPTIMIZATIONS.md).

## Performance Recommendations

### For Small Projects (< 20 registers)
- No need for split bindings
- Export time: ~80-110 ms (simple.rdl, medium.rdl)
- Build time: ~7-9 s for a wheel
- **Recommendation**: Use default settings

### For Medium Projects (20-100 registers)
- Split bindings matter once there are many distinct register types
- Export time: ~0.2-0.4 s (large.rdl: 201 ms; synthetic 100 registers: 395 ms)
- Build time: ~9.5 s for a wheel of large.rdl (83 registers, 36 register types)
- **Recommendation**: Use `--split-by-hierarchy` for cleaner organization

### For Large Projects (100+ registers)
- Split bindings help maps with many distinct register types (the default splits above 100)
- Export time: ~0.4-1.4 s up to 288 registers
- Build time: realistic_mcu.rdl drops from 41.8 s (one bindings file) to 13.1 s with `--split-bindings 30`
- **Recommendation**: Use `--split-bindings` with files of similar size, or `--split-by-hierarchy`

### For Real-World MCU/SoC Projects (200-400+ registers)
- Split bindings are essential when register types are mostly distinct
- Export time: ~1.2-1.4 s for realistic_mcu.rdl (288 registers)
- Build time: 13-42 s for a clean CMake build at `-j 14`, depending on split mode; 31.8 s for a default wheel
- **Recommendation**: `--split-bindings 30` gave the shortest build for realistic_mcu.rdl (117 register types); `--split-by-hierarchy` was close (14.1 s)
- For maps far beyond this size, consider the build-free data backend

## Interpreting Benchmark Statistics

### Key Metrics

- **Min**: Best-case performance (warmed up, no interference)
- **Max**: Worst-case performance (includes outliers)
- **Mean**: Average performance (most representative)
- **StdDev**: Variability (lower is more consistent)

### What to Look For

1. **Low StdDev**: Indicates consistent, predictable performance
2. **Mean close to Min**: Suggests minimal overhead
3. **Large Max**: May indicate system interference (other processes)

### Comparing Runs

When comparing different approaches:
1. Look at Mean for typical performance
2. Check StdDev for consistency
3. Run multiple times to confirm trends
4. Use same hardware/conditions for fair comparison

## Continuous Monitoring

### Tracking Performance Over Time

1. **Baseline**: Establish baseline with current version
   ```bash
   pytest benchmarks/ --benchmark-only --benchmark-save=baseline
   ```

2. **After Changes**: Run and compare
   ```bash
   pytest benchmarks/ --benchmark-only --benchmark-compare=0001
   ```

3. **CI Integration**: GitHub workflow runs benchmarks automatically

### Performance Regression Detection

Watch for:
- Mean time increase > 10% without code changes (system issue)
- Mean time increase > 20% after code changes (potential regression)
- StdDev increase (new source of variability)

## Real-World Validation

### Testing with Production Designs

For production validation:
1. Export your actual RDL files
2. Measure export + build time
3. Compare with benchmark predictions
4. Report significant deviations

### Expected vs Actual

If actual performance differs significantly from benchmarks:
- Check system resources (CPU, RAM)
- Verify compiler optimization settings
- Look for unusual RDL features (deep nesting, many arrays)
- File issue with example if reproducible regression

## Benchmark Maintenance

### When to Update Benchmarks

- Major algorithm changes
- New optimization features
- Adding real-world test cases
- Performance regression fixes

### Adding New Benchmarks

See `benchmarks/README.md` for guide on adding:
- New RDL test files
- New benchmark test cases
- Real-world design examples

## Performance Goals

Based on benchmarks, the project aims to:

1. **Export**: < 1ms per register (currently 2.4 ms for large.rdl and 4.2 ms for realistic_mcu.rdl, including SystemRDL compile)
2. **Build**: < 1s per register with split bindings (realistic_mcu.rdl: 0.05-0.15 s per register for a clean CMake build at `-j 14`)
3. **Memory**: < 100MB for designs with 1000+ registers (the 1,000-register scale-envelope export peaks at 79 MiB RSS)
4. **Scalability**: Linear or better scaling to 1000+ registers (scale-envelope export: 0.18 s at 1,000 registers, 13.3 s at 100,001)

## Reporting Performance Issues

If you encounter performance issues:

1. Run benchmarks on your system
2. Save results: `pytest benchmarks/ --benchmark-only --benchmark-json=results.json`
3. Include system info (OS, CPU, Python version)
4. Attach your RDL file (if possible)
5. File issue with benchmark data

## Further Reading

- [Benchmark README](README.md): Complete benchmark documentation
- [Real-World Sources](REAL_WORLD_SOURCES.md): Production RDL examples
- [Compilation Optimizations](../COMPILATION_OPTIMIZATIONS.md): Build optimization guide
- [pytest-benchmark docs](https://pytest-benchmark.readthedocs.io/): Tool documentation
