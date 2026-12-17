# 整机测试实时进度与实测详情

本次功能配合 [整机上位机 0.4.6+20261217.3](https://github.com/sss836/rp1-monitor-app/tree/v0.4.6%2B20261217.3) 和 [量产后端 0015](https://github.com/sss836/rp1-system-test-factory/tree/codex/ledger-recovery-20261217) 使用。

上位机同步当前整机的台账后，工厂端可在「整机测试实时进度」中打开「实测详情」。页面按 SN 和轮次读取已同步的实测项、人员、时间、备注、曲线和附件。未最终提交的轮次也能查看，缺件与未测项保留提示。正式报告和审批仍使用原入口。

- `frontend/src/outgoing/OutgoingTests.tsx` 负责选择整机和轮次，`ProcessEvidence.tsx` 展示项目和证据，按需读取附件并校验内容。
- `backend/app/api/routes/outgoing_tests.py` 提供只读的 `/api/v1/factory/outgoing/ledger/{sn}/cycles/{n}/evidence` 及带摘要和分块号的读取接口，沿用工厂端权限。
- 运行前端检查时在 frontend 目录执行 `npm ci` 和 `npm run check`。网关测试在 backend 目录执行 `python -m pytest tests/test_outgoing_tests.py`，使用模拟读取器。

本分支以台账开发分支为基础，包含工厂出厂页面和对应的网关增量。PLC 客户端以及无关的研究平台页面保持原分支版本。
