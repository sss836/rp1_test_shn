# 工厂与研发工作端

登录沿用原大屏的品牌、挥手机器人和右侧表单。初始密码需要修改时先改密，之后选择工作端。创建账号、首次改密和账户设置要求密码 8 至 1024 个字符，系统管理员至少 12 个字符，且都不能全是数字（见下文“密码规则与登录锁定”）。修改自己的密码仍需核对当前密码。

| 账号角色 | 工作端 | 工厂操作 |
| --- | --- | --- |
| SYSTEM_ADMIN | 工厂、研发 | 两端管理、账号归属、平台数据提交与审批 |
| FACTORY_VIEWER（量产测试执行者） | 工厂 | 上位机录入、上传、追加修正，查看量产结果和报告，查看台架与已批准的平台工厂记录 |
| FACTORY_REVIEWER（量产测试管理员） | 工厂 | 执行者权限、申请工厂账号、平台工厂记录复核。量产整机审核及放行沿用飞书流程 |
| TEST_EXECUTOR、VIEWER | 研发 | 按原有研发执行权限或 Campaign 授权访问研发数据 |

账号归属来自服务端角色。管理员在用户管理中填写变更理由。数据库核对预期角色、锁定目标账户，角色变更、撤销旧会话和写入审计在同一事务内完成。已有账号按原角色映射，个人密码哈希沿用。

## 页面和数据

- `frontend/src/App.tsx`、`WorkspaceChoice.tsx` 和 `outgoing/FactoryNavigation.tsx` 管理选端、菜单和深链接。研发整机总览及曲线工作台沿用现场版本。
- `frontend/src/outgoing/OutgoingTests.tsx` 提供出厂总览、整机台账、检验目录和结果报告。目录内有 13 个项目和 19 个子项。整机详情可核对逐项结果、原始 17 列、审核历史和证据清单。部分提交的原始行与完整快照可分别查看。报告按钮读取量产系统生成的最新 PDF。
- `frontend/src/pages/FactoryPage.tsx` 承载平台原有工厂测试、台架状态、整机 CSV 提交与审核、采集归档及曲线入口。
- `backend/app/core/auth.py` 在业务路由前核对账号端别。`database/sql/068_workspace_access.sql` 约束表级可见性、历史工厂审批和台架监控；批准、核实、原文件哈希、撤销会话等继续按各自的服务端规则处理。
- `backend/app/api/routes/outgoing_tests.py` 提供固定的量产查询、报告和证据读取接口。`backend/app/services/outgoing_tests.py` 在现场集成模式下按当前账号读取本机量产库。部署与配套上位机的版本见 [量产上位机与 8443 大屏](../deployment/manufacturing/README.md)。

## 现场数据与账户

平台通过同一个 HTTPS 入口服务浏览器和上位机。量产工位使用大屏账号登录，上位机默认立即发送状态，之后每 300 秒共享一次。断网后在下一周期发送最新观察。出厂总览显示工位在线状态、当前观测到的机器人、正在记录的测试名称和最近上报时间。完成本地测试并核实后，由人员显式提交原始结果与证据，追加修正保留原始归档。现场量产服务使用新数据库，未导入外部旧记录。未接入飞书期间，仅执行本地整机状态汇总，审核及放行任务留在队列。

系统管理员在工厂端直接新建账号，设置初始密码并指定量产测试管理员或量产测试执行者。工厂账号首次使用须改密。量产执行者可以补充证据、追加修正版本。

## 工厂老化上位机

`rp1-test-hmi` 选择「工厂模式」，填写已登记的台架编号，例如 `A8`，然后用整机上位机的量产账号登录。`backend/app/core/auth.py` 的 `factory_aging_route_allowed` 开放工位心跳、当前台架样机和已签名的软件更新下载。`database/sql/073_factory_aging_access.sql` 核对启用的工厂台架和归档所属人。样机下拉显示本台架中本人归档和已批准的工厂 SN，新 SN 仍可手工填写并保留大小写与前导零。

测试结束先在本机保留 CSV。上位机 `3.0.44` 在操作员核实并提交后，按 `reliability_v1` 保存原文件，校验哈希和分段，追加核实记录并读取待审回执。相同请求重试使用原执行身份和幂等键。选择「其他」提交的归档须补齐正式用例和执行上下文后才能批准进入正式统计。量产执行者的权限覆盖本人归档核实与提交、软件更新检查及下载。审核、软件发布、研发数据和电机固件维护各自使用原有权限。

整机 `rp1-monitor-app` 和老化 `rp1-test-hmi` 共用账号体系，各自使用对应的安装包及更新渠道。老化上位机登录后从标题栏「检查更新」下载适配系统和架构的已发布版本。

## 密码规则与登录锁定

- **新设或修改的密码**：管理员新建账号（`POST /api/v1/admin/users`）和本人改密（`POST /api/v1/auth/change-password`）都由 `backend/app/core/password_policy.py` 校验：至少 8 个字符，且不能全是数字（全角数字同样算数字）；角色为 `SYSTEM_ADMIN` 的账号至少 12 个字符。种子管理员口令 `SEED_ADMIN_PASSWORD` 在启动时按 12 位规则校验，不符合时 API 不启动。不符合时返回 HTTP 422、错误码 `password_policy_violation`，不写入数据库。网页的改密页、账户设置和用户管理用 `frontend/src/passwordPolicy.ts` 先做同样的提示，以后端为准。
- **原有不合规密码**：所有人员账号（工厂、研发和系统管理员）登录成功时，如果密码不符合其角色的规则，登录事务内调用 `iam.auth_require_password_change` 设置 `must_change_password=true` 并写审计事件 `PASSWORD_CHANGE_REQUIRED`。登录响应即返回该标记；改密前只能访问 `/api/v1/auth/me`、`/api/v1/auth/change-password`、`/api/v1/auth/logout`，量产服务回调的 `/api/v1/factory/site-identity` 同样返回 403 `password_change_required`。改为合规密码后标记清除，其他会话被撤销。审计事件的 `policy` 为 `MIN_8_NOT_ALL_DIGITS` 或 `MIN_12_NOT_ALL_DIGITS`。PLC 上位机不提供改密界面，研发账号被要求改密时，须先在网页完成改密，再回到上位机登录。
- **登录锁定**：同一账号连续 5 次登录失败后锁定 15 分钟。计数和锁定截止时间保存在 PostgreSQL `iam.user_credential.failed_attempts`、`locked_until`，由 `iam.auth_record_login_failure_v2` 在行锁内更新，多个 API 进程共享，API 重启后保持。锁定期间即使密码正确也拒绝，且不再计数、不延长锁定；锁定到期后的下一次失败从 1 重新计数。登录成功或改密将计数清零。锁定、密码错误和不存在的用户名返回同一 401 响应，避免暴露账号是否存在。每次失败写入 `audit.security_event`（`LOGIN_FAILURE`，元数据含 `failed_attempts`、`locked_until`、`counted`、`lock_started`）。

## 独立只读部署

使用外部量产只读服务的其他站点可启用 `deployment/compose.mfg-reader.yml`，用 `MFG_READER_FILE` 指向仓库外的凭据文件，设置 `MFG_READER_ORIGIN` 与相应的可信 CA。现场 8443 采用 `MFG_SITE_INTEGRATED=true`，使用当前登录人访问，无需配置独立查看账号。
