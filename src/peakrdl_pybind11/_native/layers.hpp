#pragma once
#include "master.hpp"
#include <unordered_set>

namespace peakrdl {
class Cache : public MiddlewareMaster {
    // ``version`` names one window state. A read that re-entered Python fills
    // only the state it started from, as the Python fallback's tuple identity.
    struct Entry { double expiry; uint64_t value; size_t width; bool populated; uint64_t version; };
    std::unordered_map<uint64_t, Entry> entries_;
    std::unordered_set<uint64_t> blocked_;
    uint64_t versions_ = 0;
    py::object clock_, unsupported_;
    double now() { return clock_.is_none() ? seconds() : clock_().cast<double>(); }
public:
    Cache(py::object inner, py::object clock) : MiddlewareMaster(std::move(inner)), clock_(std::move(clock)),
        unsupported_(py::module_::import("peakrdl_pybind11.runtime.errors").attr("NotSupportedError")) {}
    void set_blocked(const std::vector<uint64_t> &addresses) {
        blocked_ = std::unordered_set<uint64_t>(addresses.begin(), addresses.end());
        // A newly attached SoC may change read policy at an existing address.
        entries_.clear();
    }
    void cache_for(uint64_t address, double duration) {
        // The clock may re-enter (attach_soc, invalidate): read it before the
        // policy check and before taking a reference into the map.
        double expiry = now() + duration;
        if (blocked_.count(address)) {
            auto error = unsupported_("cannot cache destructive or volatile register at " + std::to_string(address));
            PyErr_SetObject(unsupported_.ptr(), error.ptr());
            throw py::error_already_set();
        }
        entries_[address] = {expiry, 0, 0, false, ++versions_};
    }
    void invalidate(py::object address) {
        if (address.is_none()) entries_.clear();
        else entries_.erase(address.cast<uint64_t>());
    }
    uint64_t raw_read(uint64_t a, size_t w) { return inner->read(a, w); }
    uint64_t read(uint64_t a, size_t w) override {
        if (!entries_.count(a)) return inner->read(a, w);
        // A Python clock may invalidate or re-attach the cache. Look the entry
        // up only after it returns, as below for the inner read.
        double t = now();
        auto it = entries_.find(a);
        if (it == entries_.end()) return inner->read(a, w);
        if (t >= it->second.expiry) {
            entries_.erase(it);
            return inner->read(a, w);
        }
        if (it->second.populated && it->second.width == w) return it->second.value;
        Entry window = it->second;
        uint64_t value = inner->read(a, w);
        // Inner transports may re-enter Python and mutate the cache. Never
        // retain an unordered_map iterator across such a call.
        it = entries_.find(a);
        if (it != entries_.end() && it->second.version == window.version)
            it->second = {window.expiry, value, w, true, ++versions_};
        return value;
    }
    void write(uint64_t a, uint64_t v, size_t w) override {
        entries_.erase(a); // also invalidate on a failed transport write
        inner->write(a, v, w);
    }
};
class Observers : public MiddlewareMaster {
    struct Subscription { py::object hook, predicate; };
    std::vector<Subscription> reads_, writes_;
    std::unordered_map<uint64_t, std::string> paths_;
    py::object event_, coerce_, resolver_, clock_;
    py::object add(std::vector<Subscription> &hooks, py::object hook, py::object where) {
        hooks.push_back({hook, coerce_(where)});
        return hook;
    }
    bool remove(std::vector<Subscription> &hooks, py::handle hook) {
        for (auto it = hooks.begin(); it != hooks.end(); ++it)
            if (it->hook.is(hook)) {
                // Release after erasing: a finalizer may re-enter this chain.
                Subscription removed = std::move(*it);
                hooks.erase(it);
                return true;
            }
        return false;
    }
    void dispatch(std::vector<Subscription> &hooks, bool write, uint64_t address, uint64_t value) {
        if (hooks.empty()) return; // no event, clock, resolver or Python call
        const char *op = write ? "write" : "read";
        std::string path;
        if (!resolver_.is_none()) path = resolver_(address, op).cast<std::string>();
        else {
            auto it = paths_.find(address);
            if (it != paths_.end()) path = it->second;
        }
        double timestamp = clock_.is_none() ? seconds() : clock_().cast<double>();
        auto event = event_(path, address, value, op, timestamp);
        // Index iteration matches Python list dispatch when a callback changes
        // subscriptions. Hold just the current pair alive, without copying a list.
        for (size_t i = 0; i < hooks.size(); ++i) {
            py::object hook = hooks[i].hook, predicate = hooks[i].predicate;
            if (predicate.is_none() || predicate(event).cast<bool>()) hook(event);
        }
    }
public:
    Observers(py::object inner, py::object resolver, py::object clock)
        : MiddlewareMaster(std::move(inner)), resolver_(std::move(resolver)), clock_(std::move(clock)) {
        auto module = py::module_::import("peakrdl_pybind11.runtime.observers");
        event_ = module.attr("Event");
        coerce_ = module.attr("_coerce_predicate");
    }
    void set_paths(std::unordered_map<uint64_t, std::string> paths) { paths_ = std::move(paths); }
    py::object add_read(py::object fn, py::object where) { return add(reads_, fn, where); }
    py::object add_write(py::object fn, py::object where) { return add(writes_, fn, where); }
    bool remove_read(py::object fn) { return remove(reads_, fn); }
    bool remove_write(py::object fn) { return remove(writes_, fn); }
    static void release(std::vector<Subscription> &hooks) {
        // Python list.clear() order: empty the member first, then drop references
        // from the back. A hook's finalizer may re-enter add/remove/clear.
        std::vector<Subscription> released;
        released.swap(hooks);
        while (!released.empty()) released.pop_back();
    }
    void clear() { release(reads_); release(writes_); }
    size_t size() const { return reads_.size() + writes_.size(); }
    static py::tuple hooks_tuple(const std::vector<Subscription> &hooks) {
        // Snapshot first: allocating the tuple may run a finalizer that edits hooks.
        std::vector<py::object> snapshot;
        snapshot.reserve(hooks.size());
        for (const auto &s : hooks) snapshot.push_back(s.hook);
        py::tuple out(snapshot.size());
        for (size_t i = 0; i < snapshot.size(); ++i) out[i] = snapshot[i];
        return out;
    }
    py::tuple read_hooks() const { return hooks_tuple(reads_); }
    py::tuple write_hooks() const { return hooks_tuple(writes_); }
    void after_read(uint64_t a, uint64_t v, size_t) override { dispatch(reads_, false, a, v); }
    void after_write(uint64_t a, uint64_t v, size_t) override { dispatch(writes_, true, a, v); }
};
} // namespace peakrdl
