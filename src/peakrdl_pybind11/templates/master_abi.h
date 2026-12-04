/* Stable cross-extension ABI. No C++ types or exceptions cross this boundary.
 * Calls require the GIL; failure returns -1 with a Python exception set.
 * The capsule owns ctx and invokes destroy exactly once on final release.
 */
#ifndef PEAKRDL_MASTER_ABI_H
#define PEAKRDL_MASTER_ABI_H
#include <stddef.h>
#include <stdint.h>
#define PEAKRDL_MASTER_CAPSULE "peakrdl_pybind11.master.v1"
#define PEAKRDL_MASTER_ABI_VERSION 1
#ifdef __cplusplus
extern "C" {
#endif
typedef struct PeakRDlMasterV1 {
    uint32_t abi_version;
    uint32_t struct_size;
    void *ctx;
    int (*read)(void *, uint64_t, size_t, uint64_t *);
    int (*write)(void *, uint64_t, uint64_t, size_t);
    int (*read_many)(void *, const uint64_t *, const size_t *, uint64_t *, size_t);
    int (*write_many)(void *, const uint64_t *, const size_t *, const uint64_t *, size_t);
    void (*destroy)(void *);
} PeakRDlMasterV1;
#ifdef __cplusplus
}
#endif
#endif
