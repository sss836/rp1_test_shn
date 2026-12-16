# PLC 老化上位机 3.0.51 源码

Ubuntu 24.04 amd64，软件包版本为 `3.0.51+ubuntu24.04`。本次源码发布接续 PLC 标签 `v3.0.44`。整机上位机、Windows 串联工具及平台服务各自独立维护。

- [总成和串联标零](../../../../docs/HMI-ZERO-20261215-3.0.51.md) 支持单轴、所选轴和整组操作。固定总成沿用样机编号，串联测试无需 SN。
- [工位配置](../../../../docs/HMI-STATION-FAMILIES-20261214.md) 按雷赛 LRO 和自研 RP 分开保存。详见[参数预设](../../../../docs/HMI-MOTOR-PRESETS-20261214.md)和[RP 回读与复核](../../../../docs/HMI-RP-ZERO-20261215.md)。
- [源码清单](source-manifest.json) 记录安装包中的 365 个文件。269 个文件可以直接与仓库逐项核对。94 个预览模型、极限回放及电机维护资源随安装包提供，两个顶层启动文件由打包阶段提供。原生 SDK 的 38 个源文件摘要见 [native-sdk-runtime.json](../../../packaging/native-sdk-runtime.json)。
- [SHA256SUMS](SHA256SUMS) 对应已构建的 DEB。GitHub 自动生成的源码压缩包不含安装包、站点配置、离线运行库或工位数据。源码校验和模拟测试不能代替现场硬件验收。
