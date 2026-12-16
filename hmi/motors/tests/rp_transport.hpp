// SPDX-License-Identifier: GPL-3.0
// This file is compiled into motors_py_testing only. No SocketCAN calls.
#pragma once
#include "version_transport.hpp"
#include "drivers/rp/rp_motor_driver.hpp"

inline void bind_rp_test_transport(py::module_ &m) {
    using Bus = VersionTestTransport;
    py::class_<Bus, std::shared_ptr<Bus>>(m, "_RpTestBus")
        .def(py::init<>())
        .def("motor", [](std::shared_ptr<Bus> bus, uint16_t id, int model,
                        const std::string& interface, double offset, const std::string& type)
                -> std::shared_ptr<MotorDriver> {
            if (model < RP_6562 || model >= RP_Num_Of_Model)
                throw std::invalid_argument("Unsupported RP model");
            return std::make_shared<RPMotorDriver>(id, type, interface,
                static_cast<RP_Motor_Model>(model), offset, std::move(bus));
        }, py::arg("id"), py::arg("model"), py::arg("interface") = "rp-fake",
           py::arg("offset") = 0., py::arg("type") = "canfd")
        .def("feed", [](Bus& bus, uint32_t id, const py::bytes& data) {
            const std::string payload = data;
            canfd_frame frame{};
            if (payload.size() > sizeof(frame.data)) throw std::invalid_argument("oversized frame");
            frame.can_id = id;
            frame.len = static_cast<uint8_t>(payload.size());
            std::memcpy(frame.data, payload.data(), frame.len);
            bus.feed(frame);
        })
        .def("take_frames", [](Bus& bus) {
            py::list frames;
            for (auto& frame : bus.sent) {
                frames.append(py::make_tuple(frame.can_id, frame.flags, py::bytes(
                    reinterpret_cast<const char*>(frame.data), frame.len)));
            }
            bus.sent.clear();
            return frames;
        })
        .def_readwrite("accept_writes", &Bus::accept_checked_tx);
}
