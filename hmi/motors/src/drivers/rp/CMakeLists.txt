# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 wentywenty
# Copyright (C) 2026 lixingyi-2006
# RP1 HMI adaptation 2026-12-14, roboparty_motors a5c930a06a1648c2bc15c2c83ad0512ee9185258.

add_library(rp_motors STATIC rp_motor_driver.cpp)

target_include_directories(rp_motors
  PUBLIC
  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}>
  $<BUILD_INTERFACE:${PROJECT_SOURCE_DIR}/include>
  $<BUILD_INTERFACE:${PROJECT_SOURCE_DIR}/src>
  $<INSTALL_INTERFACE:include>
)

target_link_libraries(rp_motors PUBLIC ${PUBLIC_DEPENDENCIES} motors_canfd)
