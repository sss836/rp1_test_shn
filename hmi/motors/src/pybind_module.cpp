// SPDX-License-Identifier: GPL-3.0
// Copyright (C) 2026 Luo1imasi

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include "motor_driver.hpp"
#include "drivers/dm/dm_motor_driver.hpp"
#include "drivers/evo/evo_motor_driver.hpp"
#include "drivers/lro/lro_motor_driver.hpp"
#include "drivers/rp/rp_motor_driver.hpp"
#include "drivers/xyn/xyn_motor_driver.hpp"

namespace py = pybind11;

#ifndef RP1_SDK_MODULE_NAME
#define RP1_SDK_MODULE_NAME motors_py
#endif
#ifdef RP1_SDK_TESTING
#include "fake_motor.hpp"
#include "lro_protocol.hpp"
#include "rp_transport.hpp"
#endif

PYBIND11_MODULE(RP1_SDK_MODULE_NAME, m) {
    m.doc() = "Motor Driver Python SDK"; 

    m.attr("RP_BATCH_SLOTS") = RPMotorDriver::kBatchSlots;

    py::enum_<MotorDriver::MotorControlMode_e>(m, "MotorControlMode")
        .value("NONE", MotorDriver::MotorControlMode_e::NONE)
        .value("MIT", MotorDriver::MotorControlMode_e::MIT)
        .value("POS", MotorDriver::MotorControlMode_e::POS)
        .value("SPD", MotorDriver::MotorControlMode_e::SPD)
        .export_values();

    // Blocking native maintenance calls must not pause other station threads.
    // Argument conversion occurs with the GIL held; these methods use C++ only.
    py::class_<MotorDriver, std::shared_ptr<MotorDriver>>(m, "MotorDriver")
        .def_static("create_motor", &MotorDriver::create_motor,
            py::arg("motor_id"),
            py::arg("interface_type"),
            py::arg("interface"),
            py::arg("motor_type"),
            py::arg("motor_model"),
            py::arg("master_id_offset") = 0,
            py::arg("motor_zero_offset") = 0.0)
        .def("lock_motor", &MotorDriver::lock_motor, py::call_guard<py::gil_scoped_release>())
        .def("unlock_motor", &MotorDriver::unlock_motor, py::call_guard<py::gil_scoped_release>())
        .def("init_motor", &MotorDriver::init_motor, py::call_guard<py::gil_scoped_release>())
        .def("deinit_motor", &MotorDriver::deinit_motor, py::call_guard<py::gil_scoped_release>())
        .def("set_motor_zero", &MotorDriver::set_motor_zero, py::call_guard<py::gil_scoped_release>())
        .def("write_motor_flash", &MotorDriver::write_motor_flash, py::call_guard<py::gil_scoped_release>())
        .def("get_motor_param", &MotorDriver::get_motor_param, py::call_guard<py::gil_scoped_release>())
        .def("request_version", &MotorDriver::request_version, py::call_guard<py::gil_scoped_release>())
        .def("request_lro_probe", [](MotorDriver& driver, uint8_t code) {
            auto* lro = dynamic_cast<LroMotorDriver*>(&driver);
            return lro && lro->request_lro_probe(code);
        }, py::arg("code"), py::call_guard<py::gil_scoped_release>())
        .def("version_payload", &MotorDriver::version_payload)
        .def("set_lro_protocol_profile", &MotorDriver::set_lro_protocol_profile)
        .def("get_lro_protocol_profile", &MotorDriver::get_lro_protocol_profile)
        .def("request_lro_zero", &MotorDriver::request_lro_zero, py::call_guard<py::gil_scoped_release>())
        .def("motor_pos_cmd", &MotorDriver::motor_pos_cmd, py::arg("pos"), py::arg("spd"), py::arg("ignore_limit") = false)
        .def("motor_spd_cmd", &MotorDriver::motor_spd_cmd)
        .def("motor_mit_cmd", static_cast<void (MotorDriver::*)(float, float, float, float, float)>(&MotorDriver::motor_mit_cmd), py::call_guard<py::gil_scoped_release>())
        .def("motors_mit_cmd", [](MotorDriver& self, std::vector<float> f_p, std::vector<float> f_v,
                                        std::vector<float> f_kp, std::vector<float> f_kd, std::vector<float> f_t) {
            if (auto* rp = dynamic_cast<RPMotorDriver*>(&self)) {
                for (auto* field : {&f_p, &f_v, &f_kp, &f_kd, &f_t}) {
                    if (field->size() != RPMotorDriver::kBatchSlots) {
                        throw std::invalid_argument("RP MIT requires five arrays of exactly seven slots (index = ID - 1)");
                    }
                }
                rp->motor_mit_cmd(f_p.data(), f_v.data(), f_kp.data(), f_kd.data(), f_t.data());
                return;
            }
            float p_arr[8] = {}, v_arr[8] = {}, kp_arr[8] = {}, kd_arr[8] = {}, t_arr[8] = {};
            for (size_t i = 0; i < 8 && i < f_p.size(); i++) {
                p_arr[i] = f_p[i];
                v_arr[i] = i < f_v.size() ? f_v[i] : 0.0f;
                kp_arr[i] = i < f_kp.size() ? f_kp[i] : 0.0f;
                kd_arr[i] = i < f_kd.size() ? f_kd[i] : 0.0f;
                t_arr[i] = i < f_t.size() ? f_t[i] : 0.0f;
            }
            self.motor_mit_cmd(p_arr, v_arr, kp_arr, kd_arr, t_arr);
        }, py::arg("f_p"), py::arg("f_v"), py::arg("f_kp"), py::arg("f_kd"), py::arg("f_t"), py::call_guard<py::gil_scoped_release>())
        .def("set_motor_control_mode", &MotorDriver::set_motor_control_mode)
        .def("get_response_count", &MotorDriver::get_response_count)
        .def("get_lro_feedback_observation", &MotorDriver::get_lro_feedback_observation)
        .def("get_rp_feedback_observation", &MotorDriver::get_rp_feedback_observation)
        .def("get_feedback_count", &MotorDriver::get_feedback_count)
        .def("refresh_motor_status", &MotorDriver::refresh_motor_status, py::call_guard<py::gil_scoped_release>())
        .def("reset_motor_id", &MotorDriver::reset_motor_id, py::call_guard<py::gil_scoped_release>())
        .def("get_motor_id", &MotorDriver::get_motor_id)
        .def("get_motor_control_mode", &MotorDriver::get_motor_control_mode)
        .def("get_error_id", &MotorDriver::get_error_id)
        .def("get_motor_pos", &MotorDriver::get_motor_pos)
        .def("get_motor_spd", &MotorDriver::get_motor_spd)
        .def("get_motor_current", &MotorDriver::get_motor_current)
        .def("get_motor_iq_current", &MotorDriver::get_motor_iq_current)
        .def("get_motor_dc_bus_voltage", &MotorDriver::get_motor_dc_bus_voltage)
        .def("get_motor_dc_bus_current", &MotorDriver::get_motor_dc_bus_current)
        .def("get_motor_drive_enabled", &MotorDriver::get_motor_drive_enabled)
        .def("get_motor_feedback_header", &MotorDriver::get_motor_feedback_header)
        .def("get_motor_mos_temperature", &MotorDriver::get_motor_mos_temperature)
        .def("get_motor_temperature", &MotorDriver::get_motor_temperature)
        .def("clear_motor_error", &MotorDriver::clear_motor_error, py::call_guard<py::gil_scoped_release>())
        .def("get_can_name", &MotorDriver::get_can_name);

#ifdef RP1_SDK_TESTING
    bind_rp_test_transport(m);
    m.def("_test_create_version_motor", &version_test_motor);
    m.def("_test_lro_version_checks", &version_native_checks, py::call_guard<py::gil_scoped_release>());
    m.def("_test_lro_feedback_profiles", &lro_native_feedback_checks);
    m.def("_test_lro_command_profiles", &lro_native_command_checks);
    m.def("_test_lro_zero_profile", &lro_native_zero_checks);
    // This factory is compiled only into the separate, uninstalled test module.
    m.def("_test_create_motor", []() -> std::shared_ptr<MotorDriver> {
        return std::make_shared<FakeMotor>();
    });
#endif
}
