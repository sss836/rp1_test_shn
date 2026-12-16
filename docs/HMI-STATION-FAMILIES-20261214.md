# PLC 老化上位机 3.0.49 双品牌工位配置

2026-12-14 · Ubuntu 24.04 amd64 · 本地构建

## 操作

1. 在「样机配置与连接 → 模块与样机」选择总成和电机型号。初始为雷赛 LRO。自研 RP 对应 RP1 24 轴，选中七轴臂时自动改为同侧五轴臂，七轴选项变灰。切回雷赛保留五轴选择，允许再选七轴。
2. 打开「模块参数」，根据当前选择自动从网关读取文件。核对总成、文件名、逐轴型号、ID、零偏、Kp、Kd、方向和 CAN 设置。关闭再打开保留同一配置的本次编辑。更换总成或品牌、点击「读取网关配置」会重新载入文件，放弃未保存编辑。
3. 「导入 YAML」和「导入 RP 整机配置」仍可使用。读取网关时始终恢复首页所选文件。双击逐轴选型、整组切换和保存预设的操作仍保留。跨品牌手动修改显示为自定义预览。
4. 预览和保存均不连接电机，不切换已生效的总成。点击「应用模块配置」才向网关提交本次配置。真机 RP 仍需单独确认。新型号、标定、方向、实物与工装必须逐轴核准。未核准前不要应用到真机。原有连接、扫描和使能步骤保持独立。

## 文件与参数

默认目录为 ~/.local/state/rp1-test-hmi/config/stations/。雷赛沿用 <总成>_motors.yaml，自研使用 <总成>_motors_rp.yaml。启动器 launch.py 的 seed_configs 只补缺失文件。工位定制文件不随重装覆盖。「保存预设」仍写 motor-presets/ 下的 JSON，供手动选型复用，不回写 YAML。网关重新读取时以所选 YAML 为准。

| 总成 | 文件名前缀 | LRO | RP |
|---|---|---|---|
| 左、右七轴臂 | left_arm、right_arm | 7 | 无 |
| 左、右五轴臂 | left_short_arm、right_short_arm | 5 | 5 |
| 左、右腿 | left_leg、right_leg | 6 | 6 |
| 左、右短腿 | left_short_leg、right_short_leg | 5 | 5 |
| 腰髋 | waist_hip | 4 | 4 |
| 双足腰 | biped_waist | 14 | 14 |
| 下肢 | lower_body | 14 | 14 |
| 上肢 | upper_body | 12 | 12 |

下肢与双足腰共享 14 轴解析逻辑，分别读取各自的 YAML。自研下肢没有套用雷赛实测重力前馈系数。

RP 的 Kp、Kd 取自 roboparty_inference 49c7872c9dbb61de4b54799569d3e91d5022f4a4 的 robots/rp1_24dof/configs/default.yaml，按关节名映射至台架顺序，未使用 UFO 增益。默认策略提供增益，不能证明实际安装的自研电机型号。型号依据 24 轴资料推定，按 0=RP_6562、1=RP_8462（RMM8463）、2=RP_10062 填充。零偏 0、方向 +1 为台架占位初值，未经实机标定。出厂实物与装配方向仍需现场核对。左五轴臂 RP 的 Kp 为 35、12.5、12.5、12.5、12.5，Kd 为 2.5、0.75、0.75、0.75、0.75。

## 实现

- hmi/factory_hmi/desktop/connection_view.py 的 arrange_connection_fields 将电机型号放在总成右侧，文件名单独占一行。
- hmi/factory_hmi/desktop/app.py 的 _suggest_config、_preview_config 和 _request_config_preview 按当前选择生成文件名，通过原有客户端请求本机网关 /api/v1/config/preview。切换时清空旧表、停用应用按钮，使用请求序号隔离迟到回复。读取失败可检查 YAML 后重新读取，不能用上一套配置继续应用。确认前实际生效状态仍来自运行快照。
- hmi/factory_hmi/core/config.py 的 station_filename 统一处理两类文件。build_station_config 核对带总成标记的文件。hmi/factory_hmi/gateway/app.py 的 config_profiles 识别两个品牌的路径和对应总成。
- hmi/factory_hmi/core/motor_presets.py 的 validate_gateway_profile 核对文件、品牌、关节顺序、数据范围及总线计数。PresetBook 在手动选型时支持另一品牌的本机文件。desktop/motor_preset_editor.py 更新自定义预览，desktop/motor_selection.py 为真机复核增加零偏与方向。
- hmi/scripts/config/ 增加 10 份 RP YAML。hmi/packaging/LOCAL_VERSION 更新至 3.0.49+ubuntu24.04。没有变动整机上位机、测试上传协议或生产服务。

## 交付与检查

源码位于仓库的 `hmi/` 目录。3.0.49 打包使用上一版的依赖清单及 SDK，补齐经清单验证的 94 份既有离线资源。

- DEB 的 SHA256 为 1784e77ea4b4afcd2513dd218690abae21afdb8857f129d987214551d352dc47。已复核解包后的 5628 项 md5sums，7 组快速验证资源检查通过。
- tests/test_station_families.py 新增 35 项。相关离线回归共 535 项和 190 个子测试通过，出现 1 个 Starlette 测试依赖弃用提示。使用 DEB 解包的程序及依赖再运行 167 项通过，截图取自隔离 Qt 实例。
- 升级验证中只补充缺失的 10 份自研 YAML，原有 14 份 YAML 的哈希保持不变。解包后的网关在无控制器条件下只读解析了 12 份 LRO 和 10 份 RP 配置。
- 以上为离线验证。实机型号、方向、零偏、增益适配和长时运行需另行验收。
