# 工厂与研发工作端

登录沿用原大屏的品牌、挥手机器人和右侧表单。初始密码需要修改时先改密，之后选择工作端。创建账号、首次改密和账户设置均接受 6 至 1024 个字符，可使用纯数字并保留前导零。修改自己的密码仍需核对当前密码。

| 账号角色 | 工作端 | 工厂操作 |
| --- | --- | --- |
| SYSTEM_ADMIN | 工厂、研发 | 两端管理、账号归属、平台数据提交与审批 |
| FACTORY_VIEWER | 工厂 | 查看量产检验、报告、台架和已批准的平台工厂记录 |
| FACTORY_REVIEWER | 工厂 | 查看工厂数据，按原有流程审核平台工厂记录 |
| TEST_EXECUTOR、VIEWER | 研发 | 按原有研发执行权限或 Campaign 授权访问研发数据 |

账号归属来自服务端角色。管理员在用户管理中填写变更理由。数据库核对预期角色、锁定目标账户，角色变更、撤销旧会话和写入审计在同一事务内完成。已有账号按原角色映射，个人密码哈希沿用。

## 页面和数据

- `frontend/src/App.tsx`、`WorkspaceChoice.tsx` 和 `outgoing/FactoryNavigation.tsx` 管理选端、菜单和深链接。研发整机总览及曲线工作台沿用现场版本。
- `frontend/src/outgoing/OutgoingTests.tsx` 提供出厂总览、整机台账、检验目录和结果报告。目录内有 13 个项目和 19 个子项。整机详情可核对逐项结果、原始 17 列、审核历史和证据清单。部分提交的原始行与完整快照可分别查看。报告按钮读取量产系统生成的最新 PDF。
- `frontend/src/pages/FactoryPage.tsx` 承载平台原有工厂测试、台架状态、整机 CSV 提交与审核、采集归档及曲线入口。
- `backend/app/core/auth.py` 在业务路由前核对账号端别。`database/sql/068_workspace_access.sql` 约束表级可见性、历史工厂审批和台架监控；批准、核实、原文件哈希、撤销会话等继续按各自的服务端规则处理。
- `backend/app/api/routes/outgoing_tests.py` 只开放固定的量产查询、报告和证据读取接口。`backend/app/services/outgoing_tests.py` 使用服务端专用 MFG_VIEWER 身份。浏览器使用本平台的登录会话。量产端的测试执行、提交、飞书审批和放行继续由来源系统记录。平台本地 CSV 仍须显式核实提交，待审和驳回记录不计入正式工厂统计。

## 量产数据源

在站点已有 Compose 配置上叠加 `deployment/compose.mfg-reader.yml`，通过 `MFG_READER_FILE` 指向仓库外的只读 JSON 文件，字段为 `username` 和 `password`，仅授予量产 MFG_VIEWER 角色。文件需允许 API 容器用户读取。默认地址为 `https://mfg-test.roboparty.com`，也可通过 `MFG_READER_ORIGIN` 指向实际量产服务的 HTTPS 地址。入口需要提供量产服务的身份信息及个人账号登录接口。如使用内部 CA，可挂载公开 CA 文件并设置 `MFG_READER_CA_FILE`。

无连接配置时页面明确显示“量产数据源待接入”。故障时可重新读取；会话到期时后端重新认证一次。检验目录和原平台工厂测试独立可用。量产汇总包含模拟记录时页面显示来源提示。
