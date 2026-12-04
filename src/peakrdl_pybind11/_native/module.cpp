#include "master.hpp"
#include "sim.hpp"

using namespace peakrdl;

PYBIND11_MODULE(_native, m) {
    m.doc() = "Prebuilt native register middleware (private implementation)";
    py::class_<Master, std::shared_ptr<Master>>(m, "Master")
        .def("read", &Master::read, py::arg("address"), py::arg("width"))
        .def("write", &Master::write, py::arg("address"), py::arg("value"), py::arg("width"))
        .def("read_many", [](Master &self, py::iterable input) {
            auto ops = operations(input);
            std::vector<uint64_t> addresses, values(ops.size());
            std::vector<size_t> widths;
            addresses.reserve(ops.size()); widths.reserve(ops.size());
            for (const auto &op : ops) { addresses.push_back(op.address); widths.push_back(op.width); }
            self.read_many(addresses.data(), widths.data(), values.data(), ops.size());
            return values;
        })
        .def("write_many", [](Master &self, py::iterable input) {
            auto ops = operations(input);
            std::vector<uint64_t> addresses, values;
            std::vector<size_t> widths;
            addresses.reserve(ops.size()); widths.reserve(ops.size()); values.reserve(ops.size());
            for (const auto &op : ops) {
                addresses.push_back(op.address); widths.push_back(op.width); values.push_back(op.value);
            }
            self.write_many(addresses.data(), widths.data(), values.data(), ops.size());
        })
        .def("__peakrdl_master_capsule__", &capsule);
    py::class_<Mock, Master, std::shared_ptr<Mock>>(m, "NativeMockMaster")
        .def(py::init<>())
        .def("reset", [](Mock &self) { self.memory.clear(); })
        .def_property_readonly("size", [](Mock &self) { return self.memory.size(); })
        .def_property_readonly("memory", [](Mock &self) { return self.memory; });
    py::class_<Middleware, Master, std::shared_ptr<Middleware>>(m, "MiddlewareMaster")
        .def(py::init<py::object>(), py::arg("inner"))
        .def_readonly("inner", &Middleware::owner);
    py::class_<Recording, Middleware, std::shared_ptr<Recording>>(m, "NativeRecordingMaster")
        .def(py::init<py::object>(), py::arg("inner"))
        .def_property_readonly("events", [](Recording &self) { return event_list(self.events); })
        .def("clear", [](Recording &self) { self.events.clear(); });
    py::class_<Replay, Master, std::shared_ptr<Replay>>(m, "NativeReplayMaster")
        .def(py::init<py::object, bool>(), py::arg("events"), py::arg("strict") = true)
        .def_readwrite("strict", &Replay::strict)
        .def_property_readonly("events", [](Replay &self) { return event_list(self.events); });
    py::class_<Sim, Middleware, std::shared_ptr<Sim>>(m, "NativeSimMaster")
        .def(py::init<py::object>(), py::arg("inner"))
        .def("_set_models", &Sim::set_models);
}
