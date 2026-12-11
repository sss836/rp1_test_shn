# 整机量产测试记录：机器人随机履历、多上位机同步、最终提交与飞书报告方案

> 状态：**方案与参考代码逻辑，未实施、未部署。** 上位机仓库、量产服务和本仓库的业务代码均未修改；第 5 节参考算法放在 [docs/design-reference/factory_ledger/](design-reference/factory_ledger/)，用 13 个场景单元测试验证过（见第 9 节），未接入任何业务代码，不代表上位机、机器人或平台已具备这些行为。

## 0. 结论摘要

需求：量产测试记录保存在机器人本机，任何上位机连接后都能读到上次记录；测试数据同步到大屏；只有上位机明确“全部测完并上传”时才生成报告并发布飞书；有未通过项要提醒执行者，执行者仍选择生成时，报告不写“不通过”，写“待测试”，整体为“部分功能待测试”，不适用且未做的项目按通过计；三端记录不一致、机器人重刷镜像或更新采集端时都要能恢复，且不能把一台机器人限定给某一台上位机。

**以谁为准（一句话）：测试事实三端取并集、谁都不删别人的记录；单项当前结论用同一套确定性规则计算；“测试完成、报告、飞书”只以平台受理的最终提交为准。**

| 角色 | 定位 | 丢失后果 |
| --- | --- | --- |
| 机器人档案 | 随机携带的履历**缓存**：保存当前测试轮次的全部结论事件，让任何上位机连上即可读 | 可从平台和任一上位机恢复，不是唯一副本 |
| 上位机本地库 | 工作副本 + 原始证据 + 离线待传队列 | 证据未上传前丢失才是真丢失，须先上传再清理 |
| 平台（量产服务 mfg-api 的 PostgreSQL + 持久目录，8443 大屏经本仓库代理读取） | 长期账本；最终提交、报告、飞书、审批、正式统计的唯一判定方 | 按现有备份恢复 |

核心改造五点：

1. **记录从“每项最新一条、按时间覆盖”改为“不可变事件、按内容哈希编号”。** 三端同步就是求并集，同编号不同内容判为完整性错误，任何一端都不覆盖或删除其他端的记录。
2. **“谁更新”用因果关系判断，不用各电脑的墙钟。** 新事件记录它产生时看到的该项有效结论（`parents`），并带混合逻辑时钟（HLC）。读过机器人再复测，新结论必然覆盖旧结论；两台上位机互不知情的并发测量按时间取新并提示；互不知情的**人工**结论冲突必须由执行者裁决。
3. **机器人档案自带身份。** 档案编号、系统实例编号（重刷镜像会变）和硬件指纹放进档案头，SN 登记也随档案保存，不再放在可卸载的采集端目录。档案丢失可被识别，并从平台/上位机恢复。
4. **最终提交带 `basis`（提交方看到的事件集合摘要）。** 平台在事务内重算；平台有提交方没见过的新记录就返回 409，要求重新同步再确认，防止“旧上位机拿旧数据出报告”。
5. **报告与飞书由平台在最终提交事务提交后，经 outbox 异步生成和发送。** 报告只做展示映射（不通过/中断/待复核/未测试 → “待测试”），原始结论、审批与正式统计不改。

## 1. 依据与范围

| 仓库 | 分支/提交 | 说明 |
| --- | --- | --- |
| `sss836/rp1_test_shn` | `codex/platform-backend-20261210` @ `0c0048e`（本工作树已快进到该提交） | 平台后端 `backend/`、数据库 `database/`、前端/大屏 `frontend/` |
| `sss836/rp1-monitor-app` | `main` @ `ae1a91b`，版本 `0.4.6+20261209.1` | 整机上位机（Qt 原生工作站）及其下发到机器人的采集端管理逻辑 |
| `sss836/rp1-system-test-factory`（mfg-api） | 未获取源码 | 现场量产服务，实际接收量产上位机提交、负责归档/飞书审核/最新报告；本次只读了本仓库里的补丁 `deployment/manufacturing/system-test-factory.patch` 与代理代码 |

上位机仓库为只读克隆分析，未改动。量产服务源码未读，凡涉及其内部的结论均标明“未核对源码”。文中 `monitor:` 前缀表示 `rp1-monitor-app` 仓库内路径，其余为本仓库路径。

## 2. 现状核对

### 2.1 机器人端与上位机端（monitor 0.4.6）

| 能力 | 状态 | 依据与实际行为 |
| --- | --- | --- |
| 机器人保存逐项最新结果 | 已实现 | `monitor:src/rp1_monitor/collector_runtime.py:548-640`（`_LATEST_DIRECTORY`、`_latest_order`、`_factory_latest`）。文件 `~/.local/share/rp1-factory-results/<sha256(robot_id,sn)>.json`，`schema=1`，每个 `row_key` 只留一条，按 `(observed_at, record_id)` 大者覆盖；临时文件 + `fsync` + `os.replace` 原子写；≤512 项、≤8 MiB，单项 ≤128 KiB；同 `record_id` 不同内容拒绝。 |
| 机器人端逻辑由哪一方执行 | 事实 | `monitor:collector_manager.py:24-38 _runtime_command()` 把**连接中上位机自带的** `collector_runtime.py` base64 后经 SSH `python3 -c` 执行。即档案格式由当次连接的上位机版本解释；老版本遇到 `schema != 1` 会拒绝读取（fail-safe，但会阻塞老版本）。 |
| 机器人 SN 登记 | 已实现，但随采集端安装目录 | `collector_runtime.py:277-311`、`695-706`：`sample_sn` 写在 `~/.local/share/rp1-collector-managed/installation.json`，修改需 `expected_sample_sn` 比对。卸载 `collector_runtime.py:754 shutil.rmtree(target)` 会删掉登记；结果档案保留（`monitor:docs/COLLECTOR_MANAGEMENT.md:29`），需重新登记同一 SN 才能读回。重刷系统则两者都没了。 |
| 上位机 ↔ 机器人同步 | 已实现 | `monitor:robot_result_sync.py:306-345 synchronize()`：读机器人 → 校验 → 写 `robot_result_cache` → 计算本机条目 → 推送更新的条目 → 核对回执 → 记 `synced_generation`。触发：`desktop_robot_results.py:117-170 poll()`，每 45 秒或本机记录 generation 变化。`project_row()`（:136）用 `_rank()=(observed_at, record_id)` 比较，机器人条目较新时以“机器人保存的结果摘要”代替本机行。 |
| 未测试不进机器人 | 事实 | `robot_result_sync.py:62` `_entry()` 跳过 `未测试`。 |
| 上位机本地表 | 已实现 | `monitor:factory_store.py:601-605` `robot_result_cache(sn,row_key 主键)`、`robot_sample_binding(sample_id,robot_id,synced_generation)`；`local_records.py:38-66` 用触发器维护 `record_dirty.generation`。`factory_store.py:850-856 _check_identity()`：同一 SN 在本机永久绑定一个 `robot_id`。 |
| 提交平台 | 已实现 | `monitor:platform_workspace.py:375 _factory_submit()` → `factory_bridge.py:665 result_upload()` → SQLite outbox → `POST /api/v1/factory/robot-result-archives`（17 列 CSV + trace + 证据包，`Idempotency-Key`）。`selected_cases` 支持只提交部分项目（`platform_workspace.py:419`）；`factory_bridge.py:159 require_final_factory_results()` 要求每项为通过/不通过或机型规定的不适用。 |
| 结论枚举 | 已实现 | `monitor:factory_result_summary.py:32` `VERDICTS={未测试,通过,不通过,待复核,中断,不适用}`；`factory_bridge.py:102 final_factory_verdict()`；`factory_result_summary.py:1211 submission_verdict_blocker()` 对待复核/中断/未测试**硬拦截**。 |
| 报告 | 已实现（上位机本地） | `monitor:factory_test_report.py:363 export_test_report()` 生成 HTML/PDF；整体结论 `:396` 为 不通过/通过/未完成/不适用，**会写“不通过”**。 |
| 工位在线 | 已实现 | `monitor:display_presence.py:24` 量产工位 300 秒一次报 `/api/v1/whole-machine/presence/`；`factory_bridge.py presence` 报 `/api/v1/factory/robots/presence`。只含在线与身份，无逐项进度。 |
| 飞书 | 上位机侧仅登录 | `monitor:docs/delivery/U3.md` 量产飞书扫码 PKCE 登录；`platform_client.py:24` 有“请在飞书审批中审核”的错误映射。无报告发布。 |

### 2.2 平台侧（本仓库 0c0048e）

**先说明链路：现场量产上位机的提交不进本仓库的 `api`，而是进量产服务 `mfg-api`。**`frontend/nginx.conf:10-13` 按请求头 `X-RP1-System: MFG`（或量产客户端 Cookie）把 `frontend/nginx.conf:135` 列出的原生接口——`work-orders`、`whole-machine/presence/*`、`factory/robot-result-archives`、`factory/evidence`、`factory/sn-plan`、`factory/robots/presence`——转发到 `http://mfg-api:8000`。`mfg-api` 的源码在第三个仓库 `sss836/rp1-system-test-factory`，**本次没有拿到该仓库**，本仓库只有它的现场补丁 `deployment/manufacturing/system-test-factory.patch`（242 行）。因此下表中 `mfg-api` 的内部行为只来自补丁、代理代码和部署说明，没有核对其源码。

| 能力 | 状态 | 依据与实际行为 |
| --- | --- | --- |
| 量产归档、飞书审核、放行 | 在 `mfg-api`，未核对源码 | `deployment/manufacturing/README.md`“身份和数据”：原量产服务负责测试归档与飞书审核、放行规则；执行者可通过上位机提交完整或部分项目、补充证据、追加修正版本。上位机文档 `monitor:docs/FACTORY_RESULT_SUMMARY.md`“上传与复测”：只上传部分项目时，平台会更新该样品的“最新报告”，其他项目沿用上次结论。前端类型印证 mfg-api **已按 SN 合并已提交结果**：`frontend/src/outgoing/OutgoingTests.tsx:13-23` 有 `full`/`partial` 提交模式和按 SN 的 `UnitDetail`，`:124-125` 的“完整快照（含沿用行）”`effective_rows` 每行带 `source_archive_id`。合并与冲突规则的源码未核对。 |
| 现场飞书 | 未启用 | 同一 README：现场尚无正式飞书租户，审批任务保持待处理；补丁中的 `workers/site_projection.py` 只消费 `mfg_outbox` 里 `kind='unit.recompute'` 的整机汇总投影。`scripts/mfg_outbox_report.py` 只读统计 `mfg_outbox` 积压，用于启用飞书前评估一次会补发多少。`deployment/compose.site-manufacturing.yml:12-15` `MFG_APPROVAL_CHANNEL` 默认 `off`（归档一直待审）；可选 `feishu_approval` + `feishu-connector`（profile `feishu-events`，模块 `app.services.feishu.connector`，`:138-146`）；另有可选 `bitable-sync`（profile `bitable`，镜像标签含 `bitable-pdf`，命令 `app.workers.bitable_reviews publish-only`，`:121-137`），从命名看是把审核结果和 PDF 发布到飞书多维表格，代码未核对。 |
| 平台读取量产数据 | 已实现（代理） | `backend/app/services/outgoing_tests.py:26` `MFG_API_ORIGIN=http://mfg-api:8000`；`backend/app/api/routes/outgoing_tests.py:67-162` 提供 `/outgoing/stations`、`overview`、`units`、`unit`、`archives`、`archives/{id}/latest-report.pdf`、`approval-tasks`、`approval-tasks/{id}/recreate`（`:138`：任务失败或取消后重建飞书审批实例，结论仍由飞书决定）、`evidence/*`。8443 工厂端页面 `frontend/src/outgoing/OutgoingTests.tsx:140` 有“查看最新 PDF 报告”。 |
| 本仓库里的飞书 | 仅账号绑定与审批身份 | `database/sql/072_feishu_user_binding.sql:4-8` 给 `iam.app_user` 加唯一的 `feishu_user_id`（飞书 user_id，不接受 `ou_`/`on_` 开头的 open_id/union_id）；`backend/app/api/routes/internal.py:48 POST /internal/feishu-identities` 供 `mfg-api` 按飞书 user_id 反查平台账号、角色与审核权限。**没有**按平台账号查飞书 user_id 的接口，也没有发布报告或消息的代码。 |
| 本仓库工厂结果表 | 已实现，研发/桥接阶段通道 | `database/sql/060_factory_robot_result_archives.sql`、`backend/app/api/routes/factory_robots.py`、`backend/app/repositories/factory_robots.py`。**数据按上位机编号 `source_id` 隔离**：`factory_robot_presence` 主键 `(source_id, robot_id)`、唯一 `(source_id, serial_number)`（`060:8-17`）；逐行版本按 `(source_id, record_id, version)` 递增（`060:58`、`:254-259`）；机器人卡片按 `(source_id, robot_id, serial_number)` 聚合，只取已批准项目（`repositories/factory_robots.py:40-82`）。`robot_result_archive.revision` 是审批状态号（1 待审 → 2 已审，`060:37`、`:128`），不是测试版本。目录只收 SYS-001～SYS-012（`backend/app/services/factory_robot_results.py:21-27`），28 轴的 SYS-013 会被拒（前端 `outgoing/catalog.json:272` 已有该项）。`backend/app/core/auth.py:90-103 enforce_workspace` 使 FACTORY_VIEWER 只能发 GET、研发角色不能访问 `/api/v1/factory/*`；按代码推断，此通道的写入口实际只有 SYSTEM_ADMIN 能用（未运行验证）。 |
| 工位在线快照 | 已实现 | `database/sql/065_whole_machine_research_presence.sql:4` `integration.whole_machine_presence`（主键 `(user_id, installation_id)`，`robots` jsonb ≤32 台）；`backend/app/api/routes/whole_machine_presence.py:24 PUT /presence/{installation_id}`。量产端 300 秒发一次，660 秒无快照判离线（README“在线共享”）。只有在线、身份、当前记录名，没有逐项进度。 |
| 大屏/总览 | 已实现，只显示已提交数据 | `OutgoingTests.tsx` 出厂总览、工位共享、整机台账每 30 秒读代理接口；`TestProgress`（`:31-37`）显示“通过数 / 除不适用外的项目数”，另列不通过、待复核、中断数（未测试计入分母，不适用不计入，与第 4.9 节一致）。整机详情显示全部已提交记录，含待审和驳回；未提交的进行中结果不显示，进行中只有快照里的记录名。`frontend/src/pages/WholeMachineHome.tsx` 每 5 秒读本仓库通道（只含已批准项目，按工位+机器人分卡）；按 nginx 分流，现场量产快照不会进入这里。 |

结论：本仓库自带的工厂通道按“工位 + 机器人”分开记账，同一 SN 换工位就是另一张卡片、另一条版本链。`mfg-api` 已能按 SN 合并**已提交**的结果，但：进行中的机器人/上位机记录不经过它；任何一次部分上传都会刷新“最新报告”；没有“明确全部完成”的最终提交；飞书只有审批（默认关闭）和多维表格发布（可选）。因此服务端改造应在 `mfg-api` 现有的 SN 级合并之上扩展，而不是另起一套，见 G5、G7、G9。

## 3. 现状与需求的差距

| # | 差距 | 后果 |
| --- | --- | --- |
| G1 | 三端都是“每项最新一条”的覆盖式快照，按墙钟 `observed_at` 比大小 | 各上位机时钟偏差可让旧结果盖掉新结果；人工修改与新测量的先后关系丢失 |
| G2 | SN 登记在采集端安装目录，卸载即丢；重刷镜像后档案和登记全丢，且“新档案”和“从未测过”无法区分 | 换上位机 + 机器人重刷 = 看不到以前的结果 |
| G3 | 平台不参与机器人 ↔ 上位机同步 | 机器人档案丢失后只有当初测试的那台上位机能补回；那台不在线就补不回 |
| G4 | 机器人端格式由连接中的上位机版本解释 | 升级档案格式会让旧版本上位机读不了；车间多版本并存期必须有兼容方案 |
| G5 | 没有“全部测试完成”的最终提交；部分项目可多次上传，平台每次更新最新报告 | 不满足“明确全部测完并上传才生成报告并发飞书” |
| G6 | 报告写“不通过”；提交前对非最终结论硬拦截 | 不满足“提醒后仍可生成、报告写待测试、不适用按通过计” |
| G7 | 没有“最终提交后发布报告”的飞书消息；现有飞书能力只有审批（默认关闭）和多维表格发布（可选，未核对） | 需新增或复用现有飞书客户端，且要幂等、可重试、可观测 |
| G8 | 大屏只有在线状态 | 无逐项进度、无“待复测/已提交/报告已发”状态 |
| G9 | 本仓库通道按 `source_id`（上位机编号）隔离记账；`mfg-api` 只合并已提交结果 | 进行中的多工位记录无处汇合；本仓库总控页对同一 SN 出现多张卡片 |
| G10 | 飞书账号绑定只能“飞书 → 平台账号”反查 | 给执行者发私信需要“平台账号 → 飞书 user_id”，需新增受限的查询方式 |

## 4. 目标设计

### 4.1 数据模型

**测试轮次 `cycle`**：一台 SN 的一轮出厂测试。`cycle_id = "<SN>#<n>"`。第 1 轮隐式开启；返修复测等新轮次只能在平台在线时开启（平台对 `(sn, n)` 唯一约束），避免离线的两台上位机各开一轮。

**测试事件 `event`**（不可变，三端格式一致）：

| 字段 | 含义 |
| --- | --- |
| `event_id` | 规范化 JSON 的 SHA256，内容即编号 |
| `sn`、`cycle_id`、`row_key` | 样品、轮次、项目/子项（沿用 `SYS-001`、`SYS-010/walking` 等） |
| `kind` | `measurement`（测试得出）/ `manual`（人工结论或复核）/ `void`（作废一条误记录，必须写原因） |
| `verdict` | 通过/不通过/中断/待复核/不适用；“未测试”=没有有效事件，不作为事件写入 |
| `parents` | 产生本事件时该项的有效头；`void` 指向被作废的事件 |
| `hlc` | `(墙钟毫秒, 计数, 来源)`，保证因果在后的事件更大 |
| `origin`、`operator` | 上位机安装编号/工位编号、执行者（平台账号） |
| `summary_sha256` | 实测摘要正文（≤4000 字，沿用现有截断规则）的哈希，正文随事件存放 |
| `evidence` | 原始证据 SHA256 列表；证据本体在产生它的上位机和平台，不进机器人 |
| `legacy_record_id` | 从机器人 `schema 1` 导入时保留原 `record_id` |

**有效结论**：`project(events, cycle_id)` 对每个 `row_key`：

1. 去掉被 `void` 作废的事件；
2. 剩余事件中，没有被其他事件列为 `parents` 的就是“前沿”；
3. 前沿为空 → 未测试；只有 1 条，或多条结论相同 → 取 HLC 最大者；
4. 多条且结论不同：全是测量 → 取 HLC 最大者，标“并发测量”警告，原记录都保留；含人工结论 → **冲突**，阻止最终提交，执行者裁决时写一条 `manual` 事件，`parents` 为全部前沿。

现有上位机的人工编辑（`report_edit_history` 的 `source_token`/`edit_token`：编辑只作用于它所基于的那次来源结果）正好对应 `manual` 事件的 `parents`，语义不变。

### 4.2 以谁为准：冲突处理表

| 情况 | 处理 | 依据 |
| --- | --- | --- |
| 机器人有、上位机无 | 上位机拉取，显示“来自工位 X”，证据显示为“在工位 X/平台” | 并集 |
| 上位机有、机器人无 | 推送机器人 | 并集 |
| 平台有、机器人无（重刷/删除） | 核对 SN 后从平台回填机器人，记录“档案重建”审计 | 并集 + 身份核对 |
| 同项多条结论，存在因果先后 | 后者生效 | `parents` |
| 同项多条测量，互不知情 | 时间新者生效，显示警告 | HLC |
| 同项人工结论互不知情且不同 | 冲突，最终提交前必须裁决 | 多值寄存器 |
| 同 `event_id` 内容不同 | 完整性错误，拒绝合并，两份原件保留，告警 | 内容寻址 |
| 机器人登记 SN 与上位机/平台对该硬件的记录不同 | 不合并，阻断，人工按铭牌核对（可能换过主控） | 身份门禁（沿用 `_check_identity` 思路） |
| 平台已有最终提交后又出现新事件 | 状态变为“提交后有新记录”，需再次最终提交 → 报告第 2 版 | 最终提交 `basis` |

### 4.3 同步流程

每次上位机连接机器人、本机保存新事件（5 秒去抖）、每 45 秒（沿用现有节奏）以及最终提交前执行：

```text
上位机                         机器人(经 SSH 执行下发的 runtime)          平台
  │ 1 ledger-read ───────────────▶ 返回档案头 + 当前轮次事件编号/事件
  │ 2 GET /factory/robot-ledgers/{sn}?cycle= ───────────────────────────▶ 返回事件编号与缺失事件
  │ 3 本地 merge(本机, 机器人, 平台) → 校验完整性/身份
  │ 4 ledger-append(缺的事件) ───▶ flock 下合并、原子写、返回新编号集合
  │ 5 POST /factory/robot-ledgers/{sn}/events (幂等, 按 event_id) ─────▶ 插入缺失事件、更新进度投影
  │ 6 核对两端回执都包含期望事件后，记录 synced_generation
```

- 平台不可达：只做 1、3、4，平台缺的事件留在上位机 outbox，联网后补发；
- 机器人不可达：只做 2、3、5；
- 两端都写成功才推进 `synced_generation`，沿用 `robot_result_sync.synchronize()` 的“回执核对后再标记”模式；
- 机器人容量不足时只保存当前轮次各项的有效头（平台和上位机保留全部）。

### 4.4 任意上位机接入（不独占）

- 不加“机器人归属某台上位机”的锁。任何持有量产账号、能用机器人账户 SSH 登录的上位机都可读、可追加。
- 机器人端写入继续用现有管理锁 `~/.local/share/.rp1-collector-managed.lock` 串行化（`collector_runtime.py` `fcntl.LOCK_EX|LOCK_NB`）；因合并是求并集，获取锁失败重试即可，写入顺序不影响结果。
- 可选“正在测试”软提示：机器人档案增加 `activity`（工位、项目、开始时间、10 分钟过期），其他上位机连接时显示“工位 B 正在做站立测试”，只提示不加锁。
- 上位机本地 `_check_identity()` 的 SN↔robot_id 永久绑定改为以机器人档案的硬件指纹为准，允许经人工确认并留痕的“主控更换”重新绑定（见 4.5）。

### 4.5 机器人重刷镜像、更新采集端、换主控

档案头 `identity.json`（与结果同目录 `~/.local/share/rp1-factory-results/`，不在采集端安装目录内，卸载/更新采集端都不删）：

```json
{"schema": 2, "archive_id": "uuid4", "created_at": "...", "robot_id": "RP1-ROBOT-01",
 "os_instance_id": "/etc/machine-id 的 SHA256", "hw_fingerprint": "主控稳定序号的 SHA256",
 "sn": "实际SN", "sn_bound_at": "...", "sn_bound_by": "工位/账号", "min_reader": 2}
```

| 场景 | 识别 | 处理 |
| --- | --- | --- |
| 卸载/更新采集端 | 档案头仍在 | 无需恢复；SN 不再随采集端丢失（迁移期从 `installation.json` 读出旧 SN 写入档案头） |
| 重刷系统镜像 | 档案缺失或 `os_instance_id` 变化 | 上位机用 `hw_fingerprint`/`robot_id` 查平台 → 提示“该硬件最后登记 SN=X，最后测试于工位 Y”→ 执行者按铭牌确认 → 写档案头，回填当前轮次事件，平台记录“档案重建”审计 |
| 档案被单独删除 | 平台记录的 `archive_id` 与机器人现档案不同或机器人无档案 | 同上 |
| 换主控（SN 不变） | 同一 SN 出现新 `hw_fingerprint` | 阻断，执行者填写原因确认后，平台追加身份历史，再回填 |
| 平台不可达且本机无记录 | 无法判断是否测过 | 允许继续测试并保存；**最终提交必须联网**，届时平台做并集，历史记录不会被忽略 |

`hw_fingerprint` 来源需与机器人镜像/硬件确认：建议按顺序取设备树序列号 `/proc/device-tree/serial-number`、eMMC/NVMe 序列号、主网卡 MAC；`/etc/machine-id` 在重刷后会变，只用来识别“系统重装过”，不能当硬件身份。

**数据目录建议**：若机器人镜像有独立数据分区（例如 `/data`），把档案放到该分区并让重刷流程保留它，可从根本上避免重刷丢失；需镜像团队确认，确认前仍以平台回填为保障。

### 4.6 多版本上位机并存（机器人档案格式升级）

因为机器人端逻辑由连接中的上位机下发，升级期必须兼容：

1. 新版本写 `schema 2` 事件档案（`ledger-v2-<sha256(robot_id,sn)>.json`），**同时**派生写一份 `schema 1` 最新视图到原文件名，供旧版本读写；
2. 旧版本照旧写 `schema 1`；新版本下次连接时把 `schema 1` 中 `record_id` 不在 v2 的条目用 `import_robot_v1()` 导入为 `measurement` 事件（`legacy_record_id` 保留原编号，导入结果稳定、重复导入不产生新事件）；
3. 档案头 `min_reader` 声明最低可读版本；旧版本不认识 `schema 2` 时只读写 v1 文件，不会误改 v2；
4. 车间全部上位机升级到新版本后，再停写 v1 视图（单独评审）。

### 4.7 大屏同步

- 上位机在每次同步时把事件发到平台（第 4.3 节第 5 步），平台按 SN/轮次维护**进度投影**：适用项数、已通过、待测试（含不通过/中断/待复核/未测试）、冲突数、最后事件时间与工位、最终提交状态（无/已提交 rN/报告已生成/飞书发送失败重试中/已审批/已驳回）。
- 投影在 `mfg-api` 量产库中；8443 大屏经本仓库 `outgoing_tests` 只读代理读取（与现有 `/outgoing/units` 同一路径模式），标注“进行中数据，未提交，不计入正式统计”；在线状态继续用现有 presence。进度不依赖 300 秒 presence 周期，事件到达即更新。
- 大屏对外展示用“待复测 N 项”，有权限的详情页才显示原始结论。

### 4.8 最终提交 → 报告 → 飞书

```text
执行者点“全部测试完成并上传”
 → 上位机强制完整同步（平台必须可达；机器人未连接时提示，不强制）
 → 计算 readiness：
     硬阻断：结论冲突、SN/硬件身份不一致、本机仍有未发往平台的事件
     提醒：适用项中 不通过/中断/待复核/未测试 的项目（显示真实结论）
 → 有提醒时弹窗（默认按钮“返回复测”）：
     “以下 N 项未通过或未完成：……
      若仍生成报告，这些项目在报告中显示为‘待测试’，整体结论为‘部分功能待测试’；
      平台保留原始结论，不计入合格统计。”
     执行者逐项勾选确认并选择“仍生成报告”
 → POST /api/v1/factory/robot-ledgers/{sn}/cycles/{cycle_id}/final-submissions
     {basis_digest, event_count, acknowledged_rows, ack_note, station_id}, Idempotency-Key
 → 平台事务：锁定该 SN 轮次 → 重算 basis（不一致 409 并返回缺失事件编号）
     → 重算 readiness（硬阻断 422；acknowledged_rows 与待测试项不完全一致 422）
     → 写 final_submission(revision=n+1)、冻结有效结论与报告映射快照
     → 同事务写 factory_report（PENDING）与 mfg_outbox(report.render) → 提交
 → 报告 worker：按快照渲染 HTML/PDF，写持久目录并记 SHA256
 → 飞书 worker：群消息（SN、机型、整体结论、项目计数、报告链接）；
     有待测试项时另给执行者发私信（按飞书账号绑定），列出真实未通过项提醒复测
 → 上位机收到回执后把“已提交 rN、报告编号”写进机器人档案，任何上位机连接都能看到
```

- **证据**：原始证据只在产生它的上位机，换上位机后本机没有。每台上位机在同步事件后，后台按事件的 `evidence` SHA256 上传自己持有的证据（沿用 `monitor:chunked_upload.py` 分块续传与 `factory_evidence_upload.py` 的任务表，改为挂在事件证据而非单个归档上）。最终提交不因“证据仍在工位 X 待上传”阻断报告，但报告逐项注明证据位置；审批页显示缺失证据，由审批决定是否放行。
- **提交后又有新事件**（同一轮次）：状态“提交后有新记录”，需再次最终提交，生成第 2 版报告，飞书消息注明“更新版，替代第 1 版”。
- **审批**：最终提交同时形成现有工厂归档的待审记录；报告抬头注明“数据审批：待审核”，不当作已批准结论。被驳回时飞书通知“报告 rN 对应数据已驳回”，轮次保持开放供复测；审批通过后轮次置为 `CLOSED`，之后的新测试须开启新轮次。默认按需求在提交时发布；如需“审批后才发布”，作为平台配置项。
- **幂等**：上位机重试用同一 `Idempotency-Key`；平台对 `(cycle_id, basis_digest)` 唯一，重复提交返回原回执；飞书发送用 `notification_id`（UUID，36 字符，满足 ≤50 字符）作为请求体 `uuid` 去重键。飞书文档说明同 uuid 在 **1 小时内**至多成功发送一次，因此 worker 只在首次尝试后 1 小时内自动重试并复用同一 uuid；超过窗口仍未确认则标为 `failed`，由人员在平台“重发”（生成新 uuid 并记录操作者），避免超窗重试产生重复消息。重试只在 worker 一层进行，不叠加 HTTP 客户端重试。worker 使用租约 + 指数退避，状态 `pending/sending/sent/failed` 可在平台和大屏查看。

### 4.9 报告呈现规则（只改展示，不改事实）

| 项目情况 | 报告单项显示 | 整体计算 |
| --- | --- | --- |
| 通过 | 通过 | 通过 |
| 机型不适用（如 28 轴 UFO 特技、24 轴灵巧手），未做 | 通过（不适用） | 按通过计 |
| 适用项被登记为不适用（如无跑步策略的跑步子项，沿用现有校验） | 通过（不适用） | 按通过计 |
| 不通过 / 中断 / 待复核 / 未测试 | 待测试 | 任一存在 → “部分功能待测试” |
| 全部适用项通过 | — | 通过 |

约束：

- 报告任何位置都不出现“不通过”；但有待测试项时整体**不能**写“通过”。
- 平台归档、审批、正式统计和上位机本地记录保留真实结论（“不通过”仍按不通过统计），报告快照同时保存“显示值”和“原始值”，审计可追溯是谁在何时确认“仍生成报告”。
- 报告是对外文件，不应被当作出厂合格证明；“部分功能待测试”的样品是否放行由现有审批决定。

## 5. 参考代码逻辑

下列函数为三端共用的纯逻辑（上位机与平台引用同一份实现；机器人端只存不算）。完整文件与测试见 [factory_ledger.py](design-reference/factory_ledger/factory_ledger.py)、[test_factory_ledger.py](design-reference/factory_ledger/test_factory_ledger.py)；实施时分别放入上位机与量产服务，并共用一组契约测试数据。该目录不在 CI 的 `backend/tests` 收集范围内。

```python
VERDICTS = frozenset({"通过", "不通过", "中断", "待复核", "不适用"})   # “未测试”=无事件

def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")

@dataclass(frozen=True)
class Event:
    sn: str; cycle_id: str; row_key: str; kind: str; verdict: str | None
    hlc: tuple[int, int, str]; parents: tuple[str, ...]; origin: str
    operator: str = ""; summary_sha256: str = ""; evidence: tuple[str, ...] = ()
    legacy_record_id: str = ""
    event_id: str = field(default="", compare=False)
    # payload() 返回除 event_id 外的规范字段；create() 校验后用 SHA256(canonical(payload)) 赋编号；
    # verify() 重算编号，不符即 IntegrityError。

class HybridClock:
    """因果在后的事件 hlc 一定更大，即使各上位机墙钟有偏差。"""
    def observe(self, hlc):                      # 读到其他端事件时推进
        if (hlc[0], hlc[1]) > self.last:
            self.last = (hlc[0], hlc[1])
    def tick(self):
        wall = self.now_ms()
        last_wall, counter = self.last
        self.last = (wall, 0) if wall > last_wall else (last_wall, counter + 1)
        return (*self.last, self.origin)

def merge(*sources):
    """三端同步唯一的合并规则：按 event_id 求并集；同编号不同内容即完整性错误。"""
    merged = {}
    for source in sources:
        for event in source:
            event.verify()
            prior = merged.get(event.event_id)
            if prior is not None and prior != event:
                raise IntegrityError(f"事件 {event.event_id[:12]} 在不同端内容不一致")
            merged[event.event_id] = event
    return merged

def project(events, cycle_id):
    """每个项目的有效结论（多值寄存器语义）。"""
    rows = {}
    for e in events.values():
        if e.cycle_id == cycle_id:
            rows.setdefault(e.row_key, []).append(e)
    result = {}
    for row_key, items in rows.items():
        voided = {e.parents[0] for e in items if e.kind == "void"}
        live = [e for e in items if e.kind != "void" and e.event_id not in voided]
        superseded = {p for e in live for p in e.parents}
        frontier = tuple(sorted((e for e in live if e.event_id not in superseded), key=lambda e: e.hlc))
        if not frontier:
            result[row_key] = RowState(row_key, "未测试", None, None)
        elif len(frontier) == 1 or len({e.verdict for e in frontier}) == 1:
            result[row_key] = RowState(row_key, "有效", frontier[-1].verdict, frontier[-1], frontier)
        elif all(e.kind == "measurement" for e in frontier):
            result[row_key] = RowState(row_key, "有效", frontier[-1].verdict, frontier[-1], frontier,
                                       warning="不同上位机并发测量且结论不同，按时间取最新，原记录均保留")
        else:
            result[row_key] = RowState(row_key, "冲突", None, None, frontier,
                                       warning="不同上位机给出相互未知的人工结论，须执行者裁决")
    return result

def head_ids(state):
    """新事件的 parents：当前有效头；冲突时为全部前沿（裁决覆盖它们）。"""
    if state is None:
        return ()
    if state.status == "冲突":
        return tuple(e.event_id for e in state.frontier)
    return (state.head.event_id,) if state.head else ()

def basis_digest(events, cycle_id):
    return hashlib.sha256(canonical(sorted(i for i, e in events.items() if e.cycle_id == cycle_id))).hexdigest()

def plan_sync(local, robot, backend, *, robot_archive_id, known_archive_id, current_cycle, robot_capacity=2048):
    """robot/backend 为 None 表示本次不可达；不可达一端保持原状，下次补齐。"""
    union = merge(local.values(), (robot or {}).values(), (backend or {}).values())
    notes, robot_reset = [], False
    if robot is not None and known_archive_id and robot_archive_id != known_archive_id:
        robot_reset = True        # 重刷镜像或档案被删
    elif robot is not None and backend is not None and set(backend) - set(robot) and not robot_archive_id:
        robot_reset = True        # 机器人无档案但平台有记录
    to_robot = ()
    if robot is not None:
        wanted = [e for i, e in union.items() if e.cycle_id == current_cycle and i not in robot]
        if len([e for e in robot.values() if e.cycle_id == current_cycle]) + len(wanted) > robot_capacity:
            heads = {s.head.event_id for s in project(union, current_cycle).values() if s.head}
            wanted = [e for e in wanted if e.event_id in heads]       # 容量不足只存有效头
        to_robot = tuple(sorted(wanted, key=lambda e: e.hlc))
    to_backend = tuple(sorted((e for i, e in union.items() if i not in backend), key=lambda e: e.hlc)) \
        if backend is not None else ()
    to_local = tuple(sorted((e for i, e in union.items() if i not in local), key=lambda e: e.hlc))
    return SyncPlan(to_robot, to_backend, to_local, robot_reset, tuple(notes))

def import_robot_v1(entry, *, cycle_id, origin="robot-schema-1"):
    """机器人 schema 1 条目 → measurement 事件；保留原 record_id，重复导入编号不变。"""
    row = entry["row"]
    return Event.create(sn=row["sample_id"], cycle_id=cycle_id, row_key=entry["row_key"],
                        kind="measurement", verdict=row["verdict"],
                        hlc=(int(_parse_ms(entry["observed_at"])), 0, row.get("station_id") or origin),
                        parents=(), origin=row.get("station_id") or origin, operator=row.get("operator", ""),
                        summary_sha256=hashlib.sha256(canonical(row)).hexdigest(),
                        legacy_record_id=entry["record_id"])

def readiness(catalog, rows):
    """硬阻断（冲突）/ 提醒（适用项非通过）/ 报告中将显示“待测试”的项目。"""
    hard, remind, pending = [], [], []
    for item in catalog:
        state = rows.get(item.row_key)
        if state and state.status == "冲突":
            hard.append(f"{item.row_key} {item.name}：多台上位机结论冲突，须先裁决")
            continue
        if not item.applicable:
            continue
        verdict = state.verdict if state and state.status == "有效" else None
        if verdict in {"通过", "不适用"}:
            continue
        pending.append(item.row_key)
        remind.append(f"{item.row_key} {item.name}：{verdict or '未测试'}")
    return Readiness(tuple(hard), tuple(remind), tuple(pending))

def accept_final_submission(backend_events, cycle_id, *, basis, catalog, acknowledged):
    """平台在锁定 SN 轮次的同一事务内调用。"""
    if basis != basis_digest(backend_events, cycle_id):
        raise StaleBasis("平台已有本上位机未同步的测试记录，请重新读取后再确认提交")   # → HTTP 409
    ready = readiness(catalog, project(backend_events, cycle_id))
    if ready.hard_blockers:
        raise ValueError("；".join(ready.hard_blockers))                               # → HTTP 422
    if set(ready.pending_rows) != set(acknowledged):
        raise ValueError("未通过或未完成项目须由执行者逐项确认后才能生成报告")          # → HTTP 422
    return ready

def report_lines(catalog, rows):
    """报告展示映射：不写“不通过”；非通过显示“待测试”；不适用且未做按通过计。"""
    lines, pending = [], False
    for item in catalog:
        state = rows.get(item.row_key)
        verdict = state.verdict if state and state.status == "有效" else None
        if not item.applicable or verdict == "不适用":
            shown = "通过（不适用）"
        elif verdict == "通过":
            shown = "通过"
        else:
            shown, pending = "待测试", True
        lines.append((item.row_key, item.name, shown))
    return lines, "部分功能待测试" if pending else "通过"
```

机器人端 runtime 新增动作（加在 `monitor:collector_runtime.py`，沿用 `_factory_latest` 的私有目录、`flock`、原子写和大小上限）：

```python
def _factory_ledger(home, root, request):
    """action=factory-ledger：读档案头与当前轮次事件，按 event_id 并集追加，同时派生 schema 1 视图。"""
    directory = _ledger_directory(home)                 # ~/.local/share/rp1-factory-results，0700
    identity = _read_or_create_identity(directory, request["robot_id"])   # 档案头；首次写入 archive_id
    if request.get("bind_sn"):                          # 绑定/恢复 SN：须带 expected_sn 做比较交换
        identity = _bind_sn(directory, identity, request["bind_sn"], request.get("expected_sn"),
                            request["actor"])
    sn = identity.get("sn")
    if sn is None:
        return {"identity": identity, "events": []}
    ledger = _load_ledger(directory, request["robot_id"], sn)            # {event_id: event}
    for event in request.get("append", [])[:256]:
        _verify_event(event, sn)                        # 重算 event_id、校验字段与长度
        prior = ledger.get(event["event_id"])
        if prior is not None and prior != event:
            raise ValueError("同一测试事件携带不同内容，已拒绝；两端原件保留")
        ledger[event["event_id"]] = event
    if request.get("append"):
        _atomic_write(directory, request["robot_id"], sn, identity, ledger)   # v2 + 派生 v1 最新视图
    cycle = request.get("cycle_id") or identity.get("current_cycle")
    return {"identity": identity, "events": [e for e in ledger.values() if e["cycle_id"] == cycle]}
```

## 6. 文件级改造清单

### 6.1 rp1-monitor-app（上位机 + 下发到机器人的 runtime）

| 文件 | 新增/修改 | 行为 |
| --- | --- | --- |
| `src/rp1_monitor/factory_ledger.py` | 新增 | 第 5 节纯逻辑：`Event`、`HybridClock`、`merge`、`project`、`plan_sync`、`import_robot_v1`、`readiness`、`report_lines`；与平台同一实现，契约测试互相比对 |
| `src/rp1_monitor/collector_runtime.py` | 修改 | 新增 `factory-ledger` 动作与档案头；`_factory_latest` 保留兼容；`set_sample_sn` 同时写档案头；卸载流程不触碰结果目录（现状已如此，补测试）；采集硬件指纹与 `machine-id` 摘要 |
| `src/rp1_monitor/station.py`、`collector_manager.py` | 修改 | 新增 `/api/v1/station/factory-ledger` 转发，响应上限沿用 9 MiB，超时沿用 15/45 秒 |
| `src/rp1_monitor/factory_store.py` | 修改 | 新表 `ledger_events`（事件只增，触发器禁止 UPDATE/DELETE）、`ledger_outbox`（待发平台）、`robot_archive_seen`（SN → archive_id/os_instance_id/hw_fingerprint）；现有测量、人工编辑写入时同步生成事件；`_check_identity` 改为可由“主控更换确认”事件解除 |
| `src/rp1_monitor/robot_result_sync.py` | 重写核心 | `synchronize()` 改为三方 `plan_sync`：机器人 + 平台 + 本机；两端回执核对后推进 `synced_generation`；保留 schema 1 导入 |
| `src/rp1_monitor/desktop_robot_results.py` | 修改 | 显示档案重建/恢复确认、并发警告、冲突裁决入口、“工位 B 正在测试”提示 |
| `src/rp1_monitor/factory_result_summary.py`、`factory_bridge.py` | 修改 | `submission_verdict_blocker` 拆为硬阻断与提醒；新增最终提交载荷 `basis_digest`、`acknowledged_rows`；原 17 列 CSV 继续作为归档附件 |
| `src/rp1_monitor/desktop_local_records.py` | 修改 | 新增“全部测试完成并上传”按钮与未通过提醒弹窗（默认“返回复测”，逐项确认）；保留现有部分项目上传，但它不触发报告/飞书 |
| `src/rp1_monitor/platform_workspace.py`、`platform_client.py` | 修改 | 新增事件同步与最终提交操作；409 时自动重新同步并重新弹窗确认，不静默重试 |
| `src/rp1_monitor/factory_test_report.py` | 修改 | 本地预览使用同一 `report_lines()` 规则，标注“本机预览，以平台报告为准” |

### 6.2 服务端（量产服务 mfg-api + 本仓库）

服务端主体应落在现场实际接收量产提交的 `mfg-api`（`rp1-system-test-factory`）。该仓库源码本次未读，下表 A 部分是按其现有补丁结构（`app/site_gateway.py`、`app/workers/mfg_worker.py`、`mfg_outbox`）提出的**建议位置**，实施前须在该仓库核对实际文件与迁移编号。

**A. 量产服务 `rp1-system-test-factory`（mfg-api）**

| 位置（建议） | 新增/修改 | 行为 |
| --- | --- | --- |
| 迁移（量产库下一编号） | 新增 | 第 7.2 节各表；事件表只增（触发器拒绝 UPDATE/DELETE），以 SN 为主键维度，`source_id` 只作为来源字段，不再作为隔离键 |
| `app/services/factory_ledger.py` | 新增 | 与上位机同一份纯逻辑（第 5 节），两仓库各放一份并用同一组契约测试数据比对 |
| `app/api/routes/factory.py`（或新路由文件） | 修改 | 第 7.1 节接口：事件批量写入/读取、硬件查 SN、开启新轮次、最终提交、报告与通知状态 |
| `app/workers/mfg_worker.py`、`app/workers/site_projection.py` | 修改 | `mfg_outbox` 新增 `ledger.progress`（更新进度投影）、`report.render`、`feishu.report`、`feishu.reminder`；`site_projection` 在飞书未配置时也要处理 `ledger.progress` 与 `report.render`，飞书类事件保留待发 |
| `app/services/feishu/` 内新增消息发送（该包已有 `connector`） | 新增 | 复用现有飞书应用配置；`POST /open-apis/im/v1/messages`，群消息 `receive_id_type=chat_id`，私信 `receive_id_type=user_id`；请求体 `uuid` 取 `notification_id` |
| 报告渲染 | 新增 | 由最终提交冻结的快照渲染 HTML/PDF，使用第 4.9 节映射；文件写入仓库外持久目录并记录 SHA256 |
| 现有部分上传与“最新报告” | 修改 | 在现有按 SN 合并（`effective_rows`/`source_archive_id`）的基础上扩展；部分/完整上传继续作为归档和审批入口；“最新报告”改为“最近一次已发布的最终提交报告”，部分上传不再刷新对外报告 |

**B. 本仓库 `rp1_test_shn`**

| 文件 | 新增/修改 | 行为 |
| --- | --- | --- |
| `frontend/nginx.conf:135` | 修改 | 量产转发正则加入 `factory/robot-ledgers(/.*)?`，与现有 `robot-result-archives` 一样只转发到 `$rp1_native_api` |
| `backend/app/services/outgoing_tests.py`、`backend/app/api/routes/outgoing_tests.py` | 修改 | 新增只读代理：`/outgoing/progress`（进度投影）、`/outgoing/units/{sn}/reports`（报告版本列表与下载）、`/outgoing/notifications`（飞书发送状态）；重发通知走现有 `site_write` 写代理，由 `mfg-api` 角色规则决定 |
| `frontend/src/outgoing/OutgoingTests.tsx`、`outgoing/display.css` 及大屏组件 | 修改 | 显示逐项进度、“进行中数据，未提交，不计入正式统计”、待复测数、最终提交版本、报告与飞书状态；“查看最新 PDF 报告”改指最终报告 |
| `backend/app/api/routes/internal.py`、`backend/app/repositories/security.py` | 修改 | 新增内部接口“按平台账号查飞书 user_id”（与现有 `/internal/feishu-identities` 同样只对 mfg-api 开放、同样鉴权），供执行者私信使用 |
| `database/sql/060_*`、`backend/app/api/routes/factory_robots.py` | 不改 | 研发/桥接阶段通道保持原样；最终提交不经此通道，避免两个入口各自出报告 |
| `docs/FACTORY_ROBOT_RECORD_SYNC_DESIGN_20261210.md`、`docs/design-reference/factory_ledger/` | 新增 | 本方案与参考实现、场景测试 |

## 7. 接口与表结构草案

### 7.1 接口（mfg-api，经 8443 同域转发）

角色列中“执行者”指 FACTORY_VIEWER（量产测试执行者，映射 MFG_OPERATOR），“管理员”“审核员”指 FACTORY_REVIEWER（量产测试管理员）与 SYSTEM_ADMIN（均映射 MFG_ADMIN，`backend/app/api/routes/auth.py:31`）；最终以 mfg-api 现有角色规则为准。

| 方法与路径 | 角色 | 请求要点 | 返回/错误 |
| --- | --- | --- | --- |
| `GET /api/v1/factory/robot-ledgers/{sn}?cycle_id=&after=` | 执行者、管理员、审核员 | 分页读取事件 | 事件列表、当前开放轮次、已知 `archive_id`、最终提交历史 |
| `POST /api/v1/factory/robot-ledgers/{sn}/events` | 执行者、管理员 | ≤256 条事件；`Idempotency-Key` | 每条 `inserted`/`existing`；同编号不同内容 409；轮次已关闭 409；身份不符 422 |
| `GET /api/v1/factory/robot-ledgers/lookup?hw_fingerprint=&robot_id=` | 执行者、管理员 | 机器人档案丢失时查候选 SN | 候选 SN、最后工位与时间、轮次状态 |
| `POST /api/v1/factory/robot-ledgers/{sn}/identity` | 执行者、管理员 | 绑定/恢复/换主控确认；`expected` 比较交换、原因必填 | 新身份记录；冲突 409 |
| `POST /api/v1/factory/robot-ledgers/{sn}/cycles` | 按第 11 节确认（默认管理员） | 开启返修复测轮次，原因必填 | 新 `cycle_id`；已有开放轮次 409 |
| `POST /api/v1/factory/robot-ledgers/{sn}/cycles/{cycle_id}/final-submissions` | 执行者、管理员 | `basis_digest`、`event_count`、`acknowledged_rows`、`ack_note`、`station_id`；`Idempotency-Key` | 201 回执（revision、report_id）；basis 过期 409 + 缺失事件编号；硬阻断或确认不全 422 |
| `GET /api/v1/factory/robot-ledgers/{sn}/reports`、`/reports/{report_id}.pdf` | 读取角色 | — | 报告版本、渲染与飞书状态、PDF |
| `POST /api/v1/factory/notifications/{id}/resend` | 管理员 | 原因必填 | 生成新 uuid 的新通知，原记录保留 |

### 7.2 表结构草案（量产库）

```sql
CREATE TABLE factory_test_cycle (
  cycle_id text PRIMARY KEY,                    -- '<SN>#<n>'
  sn text NOT NULL, n integer NOT NULL CHECK (n >= 1),
  state text NOT NULL CHECK (state IN ('OPEN','SUBMITTED','CLOSED')),
  opened_by bigint NOT NULL, opened_reason text, opened_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (sn, n)
);
CREATE UNIQUE INDEX factory_test_cycle_one_open ON factory_test_cycle(sn) WHERE state <> 'CLOSED';

CREATE TABLE factory_ledger_event (
  event_id text PRIMARY KEY CHECK (event_id ~ '^[0-9a-f]{64}$'),
  sn text NOT NULL, cycle_id text NOT NULL REFERENCES factory_test_cycle(cycle_id),
  row_key text NOT NULL, kind text NOT NULL CHECK (kind IN ('measurement','manual','void')),
  verdict text CHECK (verdict IN ('通过','不通过','中断','待复核','不适用')),
  parents text[] NOT NULL, hlc_wall bigint NOT NULL, hlc_counter integer NOT NULL, origin text NOT NULL,
  operator text NOT NULL DEFAULT '', summary jsonb NOT NULL, evidence text[] NOT NULL DEFAULT '{}',
  legacy_record_id text, received_by bigint NOT NULL, received_at timestamptz NOT NULL DEFAULT now(),
  CHECK ((kind = 'void') = (verdict IS NULL))
);
CREATE INDEX factory_ledger_event_cycle ON factory_ledger_event(cycle_id, row_key);
-- 触发器：拒绝 UPDATE / DELETE；插入时重算 event_id 与内容一致。

CREATE TABLE factory_robot_identity (          -- 当前身份，历史表只增
  sn text PRIMARY KEY, robot_id text NOT NULL, hw_fingerprint text, os_instance_id text,
  archive_id uuid, updated_at timestamptz NOT NULL
);
CREATE TABLE factory_robot_identity_history (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, sn text NOT NULL,
  change text NOT NULL CHECK (change IN ('BIND','ARCHIVE_RESET','BOARD_REPLACED','ROBOT_ID_CHANGED')),
  before jsonb, after jsonb NOT NULL, reason text, actor_id bigint NOT NULL, station_id text,
  at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE factory_final_submission (
  id uuid PRIMARY KEY, cycle_id text NOT NULL REFERENCES factory_test_cycle(cycle_id),
  revision integer NOT NULL, basis_digest text NOT NULL, event_count integer NOT NULL,
  effective_rows jsonb NOT NULL,                -- 冻结：原始有效结论
  report_rows jsonb NOT NULL,                   -- 冻结：报告显示值（第 4.9 节）
  overall text NOT NULL CHECK (overall IN ('通过','部分功能待测试')),
  acknowledged_rows text[] NOT NULL, ack_note text, executor_id bigint NOT NULL, station_id text NOT NULL,
  idempotency_key text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (cycle_id, revision), UNIQUE (cycle_id, basis_digest), UNIQUE (executor_id, idempotency_key)
);

CREATE TABLE factory_report (
  id uuid PRIMARY KEY, submission_id uuid NOT NULL UNIQUE REFERENCES factory_final_submission(id),
  state text NOT NULL CHECK (state IN ('PENDING','RENDERED','FAILED')),
  file_path text, sha256 text, rendered_at timestamptz, error_code text
);

CREATE TABLE factory_notification (
  id uuid PRIMARY KEY,                          -- 同时作为飞书 uuid（36 字符）
  report_id uuid NOT NULL REFERENCES factory_report(id),
  kind text NOT NULL CHECK (kind IN ('GROUP_REPORT','EXECUTOR_REMINDER','REJECTION_NOTICE')),
  receive_id_type text NOT NULL, receive_id text NOT NULL,
  state text NOT NULL CHECK (state IN ('PENDING','SENDING','SENT','FAILED')),
  first_attempt_at timestamptz, attempts integer NOT NULL DEFAULT 0, lease_until timestamptz,
  feishu_message_id text, error_code text, resend_of uuid REFERENCES factory_notification(id)
);

CREATE TABLE factory_progress (                 -- 大屏投影，可随时从事件重算
  cycle_id text PRIMARY KEY REFERENCES factory_test_cycle(cycle_id), sn text NOT NULL,
  applicable integer NOT NULL, passed integer NOT NULL, pending integer NOT NULL, conflicts integer NOT NULL,
  last_event_at timestamptz, last_station text, submission_state text NOT NULL, updated_at timestamptz NOT NULL
);
```

最终提交事务（伪代码，与第 5 节 `accept_final_submission` 对应）：

```python
def final_submit(conn, sn, cycle_id, body, actor, key):
    if (receipt := find_by_idempotency(conn, actor.id, key)):
        return receipt                                         # 回执丢失后的重试
    cycle = one(conn, "SELECT * FROM factory_test_cycle WHERE cycle_id=:c AND sn=:s FOR UPDATE",
                c=cycle_id, s=sn)                               # 同一 SN 轮次串行
    events = load_events(conn, cycle_id)
    ready = accept_final_submission(events, cycle_id, basis=body.basis_digest,
                                    catalog=catalog_for(sn), acknowledged=body.acknowledged_rows)
    rows = project(events, cycle_id)
    lines, overall = report_lines(catalog_for(sn), rows)
    submission = insert_submission(conn, cycle, body, actor, key, rows, lines, overall,
                                   revision=next_revision(conn, cycle_id))
    report = insert_report(conn, submission, state="PENDING")
    enqueue(conn, "report.render", report.id)                  # 同一事务写 outbox
    query(conn, "UPDATE factory_test_cycle SET state='SUBMITTED' WHERE cycle_id=:c", c=cycle_id)
    return receipt_of(submission, report, ready)
```

报告渲染成功后，worker 在同一事务里把报告置为 `RENDERED`，并写入群消息通知；若 `ready.pending_rows` 不为空，再写一条执行者私信通知。飞书 worker 只在首次尝试后 1 小时内复用同一 uuid 重试。

## 8. 失败恢复与幂等

| 故障点 | 状态 | 恢复 |
| --- | --- | --- |
| 上位机写本地事件后崩溃 | 事件已在本地只增表 | 重启后按 `ledger_outbox` 继续发平台、下次连接补机器人 |
| 机器人写到一半断电 | 临时文件未替换 | 原档案不变；`.pending-*` 下次清理；上位机重发 |
| 机器人回执丢失 | 不确定是否写入 | 重新读取，按 event_id 判断，已存在即视为成功 |
| 平台事件接收超时 | 不确定 | 同 event_id 重发，平台 `ON CONFLICT DO NOTHING`，内容不同返回 409 |
| 最终提交时平台有新事件 | 409 + 缺失事件编号 | 上位机拉取、重算、重新弹窗确认后再提交（新 basis，新 Idempotency-Key） |
| 最终提交回执丢失 | 不确定 | 同 Idempotency-Key 重试，返回原回执 |
| 报告渲染失败 | `factory_report.state=FAILED` | worker 退避重试；平台与大屏显示“报告生成失败”，不发飞书 |
| 飞书发送失败/限流 | `factory_notification.state=FAILED` | 退避重试，同 uuid 去重；超过上限人工“重发”（新 uuid，记录操作者） |
| 机器人档案与平台身份不符 | 阻断 | 人工核对铭牌；确认换主控后追加身份历史 |

## 9. 已执行的验证与未覆盖范围

已执行：在 `docs/design-reference/factory_ledger/` 运行 `python3 -B test_factory_ledger.py`（Python 3.12，标准库，未接入数据库、机器人或飞书），13 个场景测试全部通过：

1. 另一台上位机读机器人后复测，新结论覆盖旧结论；
2. 上位机墙钟慢 4000 秒时，因果在后的事件 HLC 仍更大；
3. 两台上位机并发测量结论不同 → 取新并警告；
4. 两台上位机人工结论冲突 → 阻断，裁决后恢复；
5. 作废误记录后回到上一条结论；
6. 同编号不同内容 → 完整性错误；
7. 机器人重刷（档案编号变化）→ 从平台全部回填机器人与本机；
8. 平台离线时机器人与本机仍同步，平台待补；
9. 机器人容量不足只保存有效头；
10. schema 1 旧条目导入编号稳定；
11. 报告映射：不通过→待测试，不适用按通过，整体“部分功能待测试”，全文无“不通过”；
12. 全部适用项通过 → 整体“通过”；
13. 最终提交：basis 过期 → 拒绝；未逐项确认 → 拒绝；确认后受理。

未覆盖（实施后需分别完成，不能互相替代）：

- 上位机、量产服务、本仓库三处的实际实现、迁移与单元/集成测试；
- 新旧上位机混合版本对同一机器人档案的读写兼容测试；
- 真实机器人上的档案路径、硬件指纹可读性、重刷镜像后恢复演练；
- 平台事务并发（两台上位机同时最终提交同一 SN）与 409 流程；
- 飞书真实租户的群消息、私信、限流与去重；
- 大屏进度刷新与负载；
- 现场多工位联调和长期运行观察。

## 10. 实施阶段建议

| 阶段 | 内容 | 验收 |
| --- | --- | --- |
| P1 | `mfg-api` 事件表、事件接收/读取接口、进度投影；本仓库代理与大屏；上位机生成并上报事件（机器人仍用 schema 1） | 大屏显示逐项进度；平台成为第二份完整副本 |
| P2 | 机器人档案 schema 2 + 档案头 + 派生 v1；三方同步；重刷恢复 | 混合版本测试、重刷演练通过 |
| P3 | 最终提交、提醒弹窗、报告快照与渲染、飞书 outbox | 409/幂等/飞书去重测试，测试租户联调 |
| P4 | 停用“部分上传即更新最新报告”对外发布路径（保留归档用途）；停写 v1 视图 | 全部工位升级后单独评审 |

## 11. 需要确认的事项

1. 需要 `rp1-system-test-factory` 源码访问，核对现有部分上传、`unit` 投影、“最新报告”与飞书审批的实际实现，再定 A 部分文件与迁移编号。
2. 机器人镜像是否有重刷时保留的数据分区；主控可稳定读取的硬件序号来源。
3. 飞书：现场尚无正式租户；报告发到群消息、现有多维表格（`bitable-sync`）还是两者都发；需要自建应用（发消息权限）、目标群 chat_id，以及执行者私信是否同时抄送质检/班组长。执行者须在平台“用户管理”绑定飞书 user_id 才能收到私信。
4. 报告发布时点：按需求在最终提交时发布（默认），还是审批通过后发布。
5. “适用项登记为不适用”的允许范围：沿用现有规则（仅机型不适用与无跑步策略的跑步子项），还是需要扩展并由谁审批。
6. 返修复测开启新轮次的权限（执行员自开，或需管理员）。

## 12. 实施状态（2026-12-10）

均未提交、未推送，也未部署到现场 Docker。三个仓库各自在独立工作区修改：

| 范围 | 位置 | 状态 |
|---|---|---|
| 量产后端：台账表 0014、事件接口、最终提交、PDF、飞书卡片、补发 | `rp1-system-test-factory-ledger`（分支 `claude/robot-ledger`），说明见 `docs/delivery/robot-ledger.md` | 已实现，隔离 PG 与假飞书测试通过 |
| 大屏：整机测试实时进度、整机页台账、报告下载、补发代理、nginx 路由 | 本仓库 `frontend/src/outgoing/OutgoingTests.tsx`、`backend/app/api/routes/outgoing_tests.py`、`frontend/nginx.conf` | 已实现，单元测试通过 |
| 机器人档案 schema 2（不随采集端卸载或更新丢失、CAS、同时写旧版视图） | `rp1-monitor-app-ledger` `collector_runtime.py`、`station.py` | 已实现，使用临时目录测试 |
| 上位机三方同步、重装后从平台恢复、“全部测试完成并上传”及提醒弹窗 | `rp1-monitor-app-ledger` `ledger_sync.py`、`desktop_ledger.py`、`platform_workspace.py` | 已实现，使用假机器人和假平台测试 |
| 真实机器人硬件指纹来源、真实飞书、现场部署和迁移 | — | 未验证或未执行 |
| 提醒执行者 | 量产后端 `robot_ledger.render_report`、`feishu/messages.render_card` | 已实现：提交前上位机弹窗确认；提交后 LINE 群复测卡片 @执行者（飞书身份登录时），隔离测试通过。一对一私聊未做；真实飞书送达未验证 |

## 2026-12-11 对外报告调整

上文初版把所有未完成项显示为“待测试”。现行台账实现从新提交起区分“未测试”（本轮无有效记录）、“需复测”（不通过或中断）和“待复核”（已有记录待人工核实）。冲突必须先裁决才能最终提交。PDF 列出各类数量，旧 PDF 和原始记录保持不变。台账按钮仅同步所选 SN 的当前轮次，其他机器人的本地待传记录留在原处。
