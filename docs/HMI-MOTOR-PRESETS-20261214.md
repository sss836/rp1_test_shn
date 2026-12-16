# PLC 老化上位机 3.0.48 模块参数预设

## 操作

打开「模块参数」，读取总成配置。双击「电机类型」后选雷赛 LRO 或自研 RP，按页面实际选定的物理 CAN 接口联动。双击「型号」仅更改当前行。已有匹配预设时，自动填入型号、零偏、Kp、Kd 和方向。电机 ID、接口、速率和其他台架设置不随预设变更。

整组雷赛、整组自研 RP 两个按钮作用于当前总成的全部接口。同品牌已有手改值的行保留。跨品牌缺少任一关节预设、CAN 模式不兼容、地址冲突时整次不更新。恢复导入值会丢弃当前尚未保存的修改，回到本次预览的 YAML 电机表，保留 CAN 选择。

## 首次建立自研预设

1. 选对左右侧与轴数。使用「导入 RP 整机配置」选择实装版本 robot.yaml，缺少增益时选择该版本实际使用的策略。也可使用「导入 YAML」选择已核实的 RP 台架模块文件。
2. 核对关节顺序、实际型号、ID、零偏、方向与增益。整机配置中的方向和偏置可能与工装不同。保存前确认这些值适用于同一工位的后续工装。
3. 点击「保存预设」并确认。重新打开时初始表保留所读取的文件数据。按整组按钮或切换类型、型号时再读取匹配值。重启不需要重新手填。
4. 只有使用「应用模块配置」才将所见覆盖值提交给配置网关。选择和保存不会标零、写电机固件、驱动电机、开启测试或提交平台。未验证的同品牌新型号暂留当前关节值并提示复核。确认与设备相符后才能作为该型号的预设。

## 参数来源与边界

- 11 个标准总成模板在 hmi/scripts/config/，均为雷赛。左臂七轴模板依次为 LRO_8462、4 个 LRO_6562、2 个 LRO_5550。当前自研驱动仅有 RP_6562、RP_8462、RP_10062。型号编号 0 在雷赛表示 5550，在自研表示 6562。
- 本机 rp1_deploy a42d0648ede9 的 src/inference/robots/rp1/robot.yaml 和 rp1_24dof/robot.yaml 第 17 行均为四路 LRO。GitHub roboparty_inference 的 49c7872c 版本同样为 LRO。本包没有将测试夹具里的模拟数值、整机雷赛配置或跨厂商编号作为自研预设发布。
- 本机预设保存在 RP1_HMI_STATION_CONFIG_DIR 下的 motor-presets/<总成>.json，默认位于 ~/.local/state/rp1-test-hmi/config/stations/。按总成、关节、ID、品牌、型号区分。相同键替换，不同型号保留。按品牌切换时优先最近保存的匹配型号。保存文件不按样机 SN 隔离，换工装或换样机时须核对标定，不应复用另一台电机特有的零偏。
- 仅用于「模块参数」页面。串联测试、快速验证各自加载配置。未修改运动、回默认位、数据报告、整机上位机和平台上传流程，原 YAML 未被覆盖。

## 工程实现

- hmi/factory_hmi/desktop/motor_selection.py 的 DriveDelegate 提交完整型号名。validate_selection 按真实接口核对 ID、速率、协议与预检限制。
- hmi/factory_hmi/desktop/motor_preset_editor.py 的 MotorPresetEditor 先生成整次改动，校验后更新表格。hmi/factory_hmi/desktop/app.py 负责预览、输入解析、应用与复核。
- hmi/factory_hmi/core/motor_presets.py 的 PresetBook 管理内置配置、当前 YAML、本机记录和本次编辑。save_presets 在文件锁内合并并原子替换。损坏文件不静默覆盖。
- hmi/factory_hmi/core/config.py 的 preview_station_config 返回原模板的 RP 兼容限制，_apply_motor_overrides 要求跨 RP 的完整参数并核验有限数值与方向。
- 新测试在 hmi/tests/test_station_motor_presets.py、test_preset_preflight.py、test_motor_preset_editor.py。模拟设备及离屏界面的验证不替代真实装机验收。
