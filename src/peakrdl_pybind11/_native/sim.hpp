#pragma once
#include "master.hpp"

namespace peakrdl {
enum class ReadEffect { none, clear, set };
enum class WriteEffect { plain, one_clear, zero_clear, one_set, zero_set };
struct FieldEffect {
    uint64_t bits;
    ReadEffect on_read;
    WriteEffect on_write;
    bool pulse;
};
struct RegisterModel {
    std::vector<FieldEffect> fields;
    bool read_effects = false, write_effects = false;
    uint64_t pulse_mask = 0;
    uint64_t after_read(uint64_t storage) const {
        for (const auto &f : fields) {
            if (f.on_read == ReadEffect::clear) storage &= ~f.bits;
            else if (f.on_read == ReadEffect::set) storage |= f.bits;
        }
        return storage;
    }
    uint64_t after_write(uint64_t storage, uint64_t written) const {
        uint64_t value = written;
        for (const auto &f : fields) {
            uint64_t transformed = written;
            switch (f.on_write) {
                case WriteEffect::one_clear: transformed = storage & ~written; break;
                case WriteEffect::zero_clear: transformed = storage & written; break;
                case WriteEffect::one_set: transformed = storage | written; break;
                case WriteEffect::zero_set: transformed = storage | ~written; break;
                default: break;
            }
            value = (value & ~f.bits) | (transformed & f.bits);
        }
        return value & ~pulse_mask;
    }
};
class Sim : public MiddlewareMaster {
    // Shared, immutable models: a write keeps its model alive even if the
    // inner read re-enters Python and re-attaches the SoC.
    std::unordered_map<uint64_t, std::shared_ptr<const RegisterModel>> models_;
public:
    using MiddlewareMaster::MiddlewareMaster;
    void set_models(py::dict models) {
        std::unordered_map<uint64_t, std::shared_ptr<const RegisterModel>> replacement;
        for (auto entry : models) {
            RegisterModel model;
            for (py::handle value : entry.second) {
                auto f = py::reinterpret_borrow<py::tuple>(value);
                unsigned lsb = f[0].cast<unsigned>(), width = f[1].cast<unsigned>();
                if (lsb >= 64 || width == 0 || width > 64 - lsb)
                    throw py::value_error("native simulation fields must fit in a 64-bit register");
                std::string rd = f[2].is_none() ? "" : f[2].cast<std::string>();
                std::string wr = f[3].is_none() ? "" : f[3].cast<std::string>();
                FieldEffect field{(width == 64 ? ~uint64_t(0) : (uint64_t(1) << width) - 1) << lsb,
                    rd == "rclr" ? ReadEffect::clear : rd == "rset" ? ReadEffect::set : ReadEffect::none,
                    WriteEffect::plain, f[4].cast<bool>()};
                if (wr == "woclr" || wr == "wclr") field.on_write = WriteEffect::one_clear;
                else if (wr == "wzc") field.on_write = WriteEffect::zero_clear;
                else if (wr == "woset" || wr == "wset") field.on_write = WriteEffect::one_set;
                else if (wr == "wzs") field.on_write = WriteEffect::zero_set;
                model.read_effects = model.read_effects || !rd.empty();
                model.write_effects = model.write_effects || !wr.empty() || field.pulse;
                if (field.pulse) model.pulse_mask |= field.bits;
                model.fields.push_back(field);
            }
            if (model.read_effects || model.write_effects)
                replacement.emplace(entry.first.cast<uint64_t>(),
                    std::make_shared<const RegisterModel>(std::move(model)));
        }
        models_.swap(replacement);
    }
    uint64_t read(uint64_t a, size_t w) override {
        uint64_t storage = inner->read(a, w);
        auto it = models_.find(a);
        if (it != models_.end() && it->second->read_effects) {
            uint64_t next = it->second->after_read(storage);
            if (next != storage) inner->write(a, next, w);
        }
        return storage;
    }
    void write(uint64_t a, uint64_t v, size_t w) override {
        auto it = models_.find(a);
        if (it != models_.end() && it->second->write_effects) {
            std::shared_ptr<const RegisterModel> model = it->second;
            v = model->after_write(inner->read(a, w), v);
        }
        inner->write(a, v, w);
    }
};
} // namespace peakrdl
