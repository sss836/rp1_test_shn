# RP 自研电机原生适配

本地驱动以 [roboparty_motors 固定提交](https://github.com/Roboparty/roboparty_motors/tree/a5c930a06a1648c2bc15c2c83ad0512ee9185258/src/drivers/rp) 的 RP 协议和三组量程为依据，使用本工程的 SocketCAN 写入回执、回包计数和 Python 绑定。原有 LRO 驱动、协议选择和固件功能沿用本地实现。

## 调用约定

- `src/motor_driver.cpp` 的 `MotorDriver.create_motor` 识别 `RP`。型号 `0`、`1`、`2` 分别对应 RP_6562、RP_8462、RP_10062。每条 CAN-FD 总线内 ID 限 1 到 7 且不可重复，`master_id_offset` 为 0。沿用上游接口名 `canfd` 和 `ethercanfd`，都使用本地 SocketCAN FD，未引入 EtherCAT 主站。
- `src/pybind_module.cpp` 暴露 `RP_BATCH_SLOTS = 7`。每条 RP 总线每周期只调用一次 `motors_mit_cmd`，位置、速度、Kp、Kd、力矩五组数据各 7 项，按 ID 减 1 定位。驱动按上游量程编码，未配置的槽位填充中性命令。单电机标量 MIT、独立位置和独立速度接口均拒绝执行。禁止把不支持的接口当成已执行。
- `src/drivers/rp/rp_motor_driver.cpp` 处理上游 type 6 完整反馈。只有标准 CAN ID 与注册 ID 一致、DLC 对应 20、24、32、48 或 64 字节的反馈才会刷新序号和单调时间。命令应答、查询发出、短帧均不刷新。
- `get_rp_feedback_observation()` 在首帧前返回 `None`。之后一次读取返回同一帧的八项数据，依次为序号、主机单调时钟秒、位置 rad、速度 rad/s、电流 A、电机温度 °C、MOS 温度 °C、16 位故障码。使用 `get_motor_current()` 时单位也是 A，不能标为实测力矩或母线电流。
- `get_error_id()` 保留故障字的高位。沿用 8 位返回值的 `init_motor()` 遇到超过 255 的故障时返回 255，原码在反馈快照中可查。
- 写入回执证明主机已将完整帧送交 SocketCAN。协议反馈没有已使能字段，`get_motor_drive_enabled()` 返回 `None`。不得据此推断物理使能、失能、标零或位置到达。由调用方按测试规程和后续反馈核实。

## 隔离验证

在装有 CMake、pybind11、Boost、Eigen、spdlog、fmt 与 Python 3.12 开发文件的 Ubuntu 24.04 环境下，从 `hmi/` 运行。构建目录与运行库均在独立临时路径，不操作已安装的上位机。

```bash
build=$(mktemp -d)
cmake -S motors -B "$build" -DRP1_BUILD_SDK_TESTS=ON -DRP1_NATIVE_OPTIMIZATION=OFF
cmake --build "$build" --target motors_py motors_py_testing socketcan_write_receipt --parallel 2
RP1_OFFLINE_MOTOR_SDK="$build" python3 -m pytest motors/tests/test_rp_native.py tests/test_motor_versions_native.py
"$build/socketcan_write_receipt"
```

`motors_py_testing._RpTestBus` 注入内存传输层，验证三套量程、七槽映射、故障字、高低温与电流单位、无效帧、错误长度和写入失败。独立 SocketCAN 回归程序使用 AF_UNIX 模拟写失败和超时。两者都不得随运行库安装。这些检查没有验证实物接线、型号匹配、运动与负载、真实保护响应或长期温升。
