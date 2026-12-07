#include "master.hpp"
#include "sim.hpp"
#include "layers.hpp"

using namespace peakrdl;

PYBIND11_MODULE(_native, m) {
    m.doc() = "Prebuilt native register middleware (private implementation)";
    py::class_<Master, std::shared_ptr<Master>>(m, "Master")
        .def("read", &Master::read, py::arg("address"), py::arg("width"))
        .def("write", &Master::write, py::arg("address"), py::arg("value"), py::arg("width"))
        // Same default as MasterBase.peek: forward to read.
        .def("peek", [](Master &self, uint64_t address, size_t width) { return self.read(address, width); },
             py::arg("address"), py::arg("width"))
        .def("read_many", [](Master &self, py::iterable input) {
            auto count = PyObject_LengthHint(input.ptr(), 0);
            if (count < 0) throw py::error_already_set();
            std::vector<uint64_t> addresses;
            std::vector<size_t> widths;
            addresses.reserve(static_cast<size_t>(count)); widths.reserve(static_cast<size_t>(count));
            for (py::handle op : input) {
                addresses.push_back(py::cast<uint64_t>(op.attr("address")));
                widths.push_back(py::cast<size_t>(op.attr("width")));
            }
            std::vector<uint64_t> values(addresses.size());
            self.read_many(addresses.data(), widths.data(), values.data(), addresses.size());
            return values;
        })
        .def("write_many", [](Master &self, py::iterable input) {
            auto count = PyObject_LengthHint(input.ptr(), 0);
            if (count < 0) throw py::error_already_set();
            std::vector<uint64_t> addresses, values;
            std::vector<size_t> widths;
            addresses.reserve(static_cast<size_t>(count)); widths.reserve(static_cast<size_t>(count));
            values.reserve(static_cast<size_t>(count));
            for (py::handle op : input) {
                addresses.push_back(py::cast<uint64_t>(op.attr("address")));
                widths.push_back(py::cast<size_t>(op.attr("width")));
                values.push_back(py::cast<uint64_t>(op.attr("value")));
            }
            self.write_many(addresses.data(), widths.data(), values.data(), addresses.size());
        })
        .def("__peakrdl_master_capsule__", &capsule);
    py::class_<Mock, Master, std::shared_ptr<Mock>>(m, "NativeMockMaster")
        .def(py::init<>())
        .def("reset", [](Mock &self) { self.memory.clear(); })
        .def_property_readonly("size", [](Mock &self) { return self.memory.size(); })
        .def_property_readonly("memory", [](Mock &self) { return self.memory; });
    py::class_<MiddlewareMaster, Master, std::shared_ptr<MiddlewareMaster>>(m, "MiddlewareMaster")
        .def(py::init<py::object>(), py::arg("inner"))
        .def_readonly("inner", &MiddlewareMaster::owner);
    py::class_<Recording, MiddlewareMaster, std::shared_ptr<Recording>>(m, "NativeRecordingMaster")
        .def(py::init<py::object>(), py::arg("inner"))
        .def_property_readonly("events", [](Recording &self) { return event_list(self.events); })
        .def("clear", [](Recording &self) { self.events.clear(); });
    py::class_<Replay, Master, std::shared_ptr<Replay>>(m, "NativeReplayMaster")
        .def(py::init<py::object, bool>(), py::arg("events"), py::arg("strict") = true)
        .def_readwrite("strict", &Replay::strict)
        .def_property_readonly("events", [](Replay &self) { return event_list(self.events); });
    py::class_<Sim, MiddlewareMaster, std::shared_ptr<Sim>>(m, "NativeSimMaster")
        .def(py::init<py::object>(), py::arg("inner"))
        .def("_set_models", &Sim::set_models);
    py::class_<Cache, MiddlewareMaster, std::shared_ptr<Cache>>(m, "NativeCachingLayer")
        .def(py::init<py::object, py::object>(), py::arg("inner"), py::arg("clock") = py::none())
        .def("read", [](Cache &self, uint64_t address, size_t width, bool raw) {
            return raw ? self.raw_read(address, width) : self.read(address, width);
        }, py::arg("address"), py::arg("width"), py::kw_only(), py::arg("raw") = false)
        .def("_cache_for", &Cache::cache_for)
        .def("_invalidate_cache", &Cache::invalidate)
        .def("_set_blocked", &Cache::set_blocked);
    py::class_<Observers, MiddlewareMaster, std::shared_ptr<Observers>>(m, "NativeObserverChain")
        .def(py::init<py::object, py::object, py::object>(),
             py::arg("inner"), py::arg("path_resolver") = py::none(), py::arg("clock") = py::none())
        .def("add_read", &Observers::add_read, py::arg("fn"), py::arg("where") = py::none())
        .def("add_write", &Observers::add_write, py::arg("fn"), py::arg("where") = py::none())
        .def("remove_read", &Observers::remove_read)
        .def("remove_write", &Observers::remove_write)
        .def("clear", &Observers::clear)
        .def("__len__", &Observers::size)
        .def("__bool__", [](Observers &self) { return self.size() != 0; })
        .def_property_readonly("read_hooks", &Observers::read_hooks)
        .def_property_readonly("write_hooks", &Observers::write_hooks)
        .def("_set_paths", &Observers::set_paths);
}
