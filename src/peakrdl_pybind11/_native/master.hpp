#pragma once
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <chrono>
#include <memory>
#include <unordered_map>
#include <vector>
#include "../templates/master_abi.h"

namespace py = pybind11;
namespace peakrdl {
using Clock = std::chrono::steady_clock;
inline double seconds() { return std::chrono::duration<double>(Clock::now().time_since_epoch()).count(); }
inline uint64_t mask(size_t width) {
    if (width > 8) throw py::value_error("native masters support widths from 0 to 8 bytes");
    return width == 8 ? ~uint64_t(0) : (uint64_t(1) << (width * 8)) - 1;
}
struct Op { uint64_t address, value; size_t width; };
inline std::vector<Op> operations(py::iterable input) {
    std::vector<Op> out;
    for (py::handle op : input)
        out.push_back({py::cast<uint64_t>(op.attr("address")), py::cast<uint64_t>(op.attr("value")),
                       py::cast<size_t>(op.attr("width"))});
    return out;
}
class Master {
public:
    virtual ~Master() = default;
    virtual uint64_t read(uint64_t address, size_t width) = 0;
    virtual void write(uint64_t address, uint64_t value, size_t width) = 0;
    virtual void read_many(const uint64_t *addresses, const size_t *widths, uint64_t *values, size_t n) {
        for (size_t i = 0; i < n; ++i) values[i] = read(addresses[i], widths[i]);
    }
    virtual void write_many(const uint64_t *addresses, const size_t *widths, const uint64_t *values, size_t n) {
        for (size_t i = 0; i < n; ++i) write(addresses[i], values[i], widths[i]);
    }
};
// Transport errors are reconstructed by the receiving extension, never thrown
// across a compiler/stdlib boundary.
template<class Fn> int boundary(Fn fn) noexcept {
    try { fn(); return 0; }
    catch (py::error_already_set &e) { e.restore(); }
    catch (const py::builtin_exception &e) { e.set_error(); }
    catch (const std::exception &e) { PyErr_SetString(PyExc_RuntimeError, e.what()); }
    catch (...) { PyErr_SetString(PyExc_RuntimeError, "unknown native master error"); }
    return -1;
}
struct CapsuleState {
    PeakRDlMasterV1 api;
    std::shared_ptr<Master> master;
    explicit CapsuleState(std::shared_ptr<Master> m) : master(std::move(m)) {
        api = {PEAKRDL_MASTER_ABI_VERSION, sizeof(PeakRDlMasterV1), this,
            [](void *p, uint64_t a, size_t w, uint64_t *v) -> int {
                return boundary([&] { *v = static_cast<CapsuleState *>(p)->master->read(a, w); });
            },
            [](void *p, uint64_t a, uint64_t v, size_t w) -> int {
                return boundary([&] { static_cast<CapsuleState *>(p)->master->write(a, v, w); });
            },
            [](void *p, const uint64_t *a, const size_t *w, uint64_t *v, size_t n) -> int {
                return boundary([&] { static_cast<CapsuleState *>(p)->master->read_many(a, w, v, n); });
            },
            [](void *p, const uint64_t *a, const size_t *w, const uint64_t *v, size_t n) -> int {
                return boundary([&] { static_cast<CapsuleState *>(p)->master->write_many(a, w, v, n); });
            },
            [](void *p) { delete static_cast<CapsuleState *>(p); }};
    }
};
inline py::capsule capsule(std::shared_ptr<Master> master) {
    auto *state = new CapsuleState(std::move(master));
    return py::capsule(&state->api, PEAKRDL_MASTER_CAPSULE, [](PyObject *obj) {
        auto *api = static_cast<PeakRDlMasterV1 *>(PyCapsule_GetPointer(obj, PEAKRDL_MASTER_CAPSULE));
        if (api) api->destroy(api->ctx);
    });
}
inline PeakRDlMasterV1 *validate_capsule(py::handle cap) {
    auto *api = static_cast<PeakRDlMasterV1 *>(PyCapsule_GetPointer(cap.ptr(), PEAKRDL_MASTER_CAPSULE));
    if (!api) throw py::error_already_set();
    if (api->abi_version != PEAKRDL_MASTER_ABI_VERSION)
        throw py::value_error("unsupported PeakRDL master ABI version: " + std::to_string(api->abi_version));
    if (api->struct_size < sizeof(PeakRDlMasterV1) || !api->read || !api->write ||
        !api->read_many || !api->write_many || !api->destroy)
        throw py::value_error("incomplete PeakRDL master ABI v1 table");
    return api;
}
class ForeignMaster : public Master {
    py::object owner_, cap_;
    PeakRDlMasterV1 *api_;
public:
    explicit ForeignMaster(py::object owner) : owner_(std::move(owner)),
        cap_(owner_.attr("__peakrdl_master_capsule__")()), api_(validate_capsule(cap_)) {}
    uint64_t read(uint64_t a, size_t w) override {
        uint64_t value;
        if (api_->read(api_->ctx, a, w, &value)) throw py::error_already_set();
        return value;
    }
    void write(uint64_t a, uint64_t v, size_t w) override {
        if (api_->write(api_->ctx, a, v, w)) throw py::error_already_set();
    }
    void read_many(const uint64_t *a, const size_t *w, uint64_t *v, size_t n) override {
        if (api_->read_many(api_->ctx, a, w, v, n)) throw py::error_already_set();
    }
    void write_many(const uint64_t *a, const size_t *w, const uint64_t *v, size_t n) override {
        if (api_->write_many(api_->ctx, a, w, v, n)) throw py::error_already_set();
    }
};
class PythonMaster : public Master {
    py::object owner_;
public:
    explicit PythonMaster(py::object owner) : owner_(std::move(owner)) {}
    uint64_t read(uint64_t a, size_t w) override { return owner_.attr("read")(a, w).cast<uint64_t>(); }
    void write(uint64_t a, uint64_t v, size_t w) override { owner_.attr("write")(a, v, w); }
    py::object ops(const uint64_t *a, const size_t *w, const uint64_t *v, size_t n) {
        auto cls = py::module_::import("peakrdl_pybind11.masters.base").attr("AccessOp");
        py::list out;
        for (size_t i = 0; i < n; ++i) out.append(cls(a[i], v ? v[i] : 0, w[i]));
        return out;
    }
    void read_many(const uint64_t *a, const size_t *w, uint64_t *v, size_t n) override {
        if (!py::hasattr(owner_, "read_many")) return Master::read_many(a, w, v, n);
        auto values = owner_.attr("read_many")(ops(a, w, nullptr, n)).cast<std::vector<uint64_t>>();
        if (values.size() != n) throw py::value_error("read_many returned an incorrect number of values");
        std::copy(values.begin(), values.end(), v);
    }
    void write_many(const uint64_t *a, const size_t *w, const uint64_t *v, size_t n) override {
        if (py::hasattr(owner_, "write_many")) owner_.attr("write_many")(ops(a, w, v, n));
        else Master::write_many(a, w, v, n);
    }
};
inline std::shared_ptr<Master> inner_master(py::object inner) {
    // Same-extension objects use direct virtual dispatch. Foreign extensions
    // are accepted only through the plain-C capsule, never a shared C++ cast.
    if (py::isinstance<Master>(inner)) return inner.cast<std::shared_ptr<Master>>();
    if (py::hasattr(inner, "__peakrdl_master_capsule__")) return std::make_shared<ForeignMaster>(inner);
    return std::make_shared<PythonMaster>(inner);
}
class Mock : public Master {
public:
    std::unordered_map<uint64_t, uint64_t> memory;
    uint64_t read(uint64_t a, size_t w) override {
        auto it = memory.find(a);
        return (it == memory.end() ? 0 : it->second) & mask(w);
    }
    void write(uint64_t a, uint64_t v, size_t w) override { memory[a] = v & mask(w); }
};
class Middleware : public Master {
public:
    std::shared_ptr<Master> inner;
    py::object owner;
    explicit Middleware(py::object value) : inner(inner_master(value)), owner(std::move(value)) {}
    virtual void before_read(uint64_t, size_t) {}
    virtual void after_read(uint64_t, uint64_t, size_t) {}
    virtual void before_write(uint64_t, uint64_t, size_t) {}
    virtual void after_write(uint64_t, uint64_t, size_t) {}
    uint64_t read(uint64_t a, size_t w) override {
        before_read(a, w);
        uint64_t v = inner->read(a, w);
        after_read(a, v, w);
        return v;
    }
    void write(uint64_t a, uint64_t v, size_t w) override {
        before_write(a, v, w);
        inner->write(a, v, w);
        after_write(a, v, w);
    }
};
struct Event {
    bool write;
    uint64_t address, value;
    size_t width;
    double timestamp;
    bool has_width, has_timestamp;
};
inline py::dict event_dict(const Event &e) {
    py::dict out;
    out["op"] = e.write ? "write" : "read";
    out["address"] = e.address;
    out["value"] = e.value;
    if (e.has_width) out["width"] = e.width;
    if (e.has_timestamp) out["timestamp"] = e.timestamp;
    return out;
}
inline py::list event_list(const std::vector<Event> &events) {
    py::list out;
    for (const auto &e : events) out.append(event_dict(e));
    return out;
}
class Recording : public Middleware {
    double start_ = seconds();
public:
    using Middleware::Middleware;
    std::vector<Event> events;
    void record(bool wr, uint64_t a, uint64_t v, size_t w) { events.push_back({wr, a, v, w, seconds() - start_, true, true}); }
    void after_read(uint64_t a, uint64_t v, size_t w) override { record(false, a, v, w); }
    void after_write(uint64_t a, uint64_t v, size_t w) override { record(true, a, v, w); }
    void read_many(const uint64_t *a, const size_t *w, uint64_t *v, size_t n) override {
        inner->read_many(a, w, v, n);
        for (size_t i = 0; i < n; ++i) record(false, a[i], v[i], w[i]);
    }
    void write_many(const uint64_t *a, const size_t *w, const uint64_t *v, size_t n) override {
        inner->write_many(a, w, v, n);
        for (size_t i = 0; i < n; ++i) record(true, a[i], v[i], w[i]);
    }
};
class Replay : public Master {
    size_t cursor_ = 0;
    py::object mismatch_;
    void mismatch(const Event *expected, bool wr, uint64_t a, uint64_t v, size_t w) {
        py::dict actual;
        actual["op"] = wr ? "write" : "read";
        actual["address"] = a;
        actual["width"] = w;
        if (wr) actual["value"] = v;
        py::object error = mismatch_(expected ? py::object(event_dict(*expected)) : py::none(), actual);
        PyErr_SetObject(mismatch_.ptr(), error.ptr());
        throw py::error_already_set();
    }
    const Event &consume(bool wr, uint64_t a, uint64_t v, size_t w) {
        if (cursor_ == events.size()) mismatch(nullptr, wr, a, v, w);
        const auto &e = events[cursor_];
        if (e.write != wr || e.address != a || (e.has_width && e.width != w) || (wr && e.value != v))
            mismatch(&e, wr, a, v, w);
        ++cursor_;
        return e;
    }
public:
    bool strict;
    std::vector<Event> events;
    Replay(py::object input, bool strict_) : strict(strict_) {
        mismatch_ = py::module_::import("peakrdl_pybind11.masters.recording_replay").attr("ReplayMismatchError");
        if (py::isinstance<Recording>(input)) events = input.cast<Recording &>().events;
        else for (py::handle item : input) {
            auto e = py::reinterpret_borrow<py::dict>(item);
            bool has_width = e.contains("width");
            events.push_back({e["op"].cast<std::string>() == "write", e["address"].cast<uint64_t>(),
                e.contains("value") ? e["value"].cast<uint64_t>() : 0,
                has_width ? e["width"].cast<size_t>() : 0,
                e.contains("timestamp") ? e["timestamp"].cast<double>() : 0, has_width, e.contains("timestamp")});
        }
    }
    uint64_t read(uint64_t a, size_t w) override {
        if (strict) return consume(false, a, 0, w).value;
        for (size_t i = cursor_; i < events.size(); ++i)
            if (!events[i].write && events[i].address == a) { cursor_ = i + 1; return events[i].value; }
        return 0;
    }
    void write(uint64_t a, uint64_t v, size_t w) override {
        if (strict) { consume(true, a, v, w); return; }
        for (size_t i = cursor_; i < events.size(); ++i)
            if (events[i].write && events[i].address == a && events[i].value == v) { cursor_ = i + 1; return; }
    }
};
} // namespace peakrdl
