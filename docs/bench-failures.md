# R20 基准失败记录

日期：2026-12-17 · 模型：`workbuddy/deepseek-v4.1-flash`（经本机 Magpie `http://127.0.0.1:3425/v1`；`.env` 里的 beiluoxi 网关 key 已 401 不可用，按 R20 第 4 条改用 Magpie 可连模型）

本轮结果：**18/20** 通过（成功率 90%，平均 15.3s，超时 0）——≥14/20 达标。

> 备注：history.csv 第一行 0/20（17:37）是模型路由配错导致的无效跑（沙箱回退到 `%APPDATA%\personal-agent\config.json` 的 opencode-zen 模型 → 429），不算任务失败；第二行为有效结果。


## c10_orders_summary — check_failed

- **卡在哪一步**：工具调用完成（`list_dir` → `read_text_file` → `write_file`，3 次）后，最终检查 `file_contains.excludes=["999"]` 未过；`file_matches` 已通过。

- **哪个工具**：`list_dir`, `read_text_file`, `write_file`

- **检查详情**：{"ok": false, "detail": "orders_summary.md：不应包含 '999'", "checks": [{"check": "file_contains", "ok": false, "detail": "orders_summary.md：不应包含 '999'"}, {"check": "file_matches", "ok": true, "detail": "orders_summary.md 正则检查通过"}]}

- **模型原话**：

```
已写入 `C:\Users\aaa\.config\alma\scratch\bench-c10_orders_summary-5_gizra0\workspace\orders_summary.md`。

status=paid 的订单共 5 笔，总金额 700，按客户名称字母序排列：
- Alice：2 笔，200
- Bob：1 笔，300
- Carol：2 笔，200

已排除 O5（status=cancelled）和 O6（status=pending）。
```

- **分析**：模型算对了 status=paid 的 5 笔（Alice 200 / Bob 300 / Carol 200，合计 700），但写进 orders_summary.md 时把被排除的 O5（cancelled，999）也提了一句，踩了 expect 的 excludes。按规则 14 不改 expect，如实记录。


## l01_summarize_pdf — check_failed

- **卡在哪一步**：工具调用完成（`list_dir` → `read_attachment` → `write_file`，3 次）后，检查 `file_contains.includes=["12.5"]` 未过。

- **哪个工具**：`list_dir`, `read_attachment`, `write_file`

- **检查详情**：{"ok": false, "detail": "summary.md：缺少 '12.5'", "checks": [{"check": "file_contains", "ok": false, "detail": "summary.md：缺少 '12.5'"}]}

- **模型原话**：

```
摘要写好了。文件位于：`C:\Users\aaa\.config\alma\scratch\bench-l01_summarize_pdf-q416kob5\workspace\summary.md`

内容如下：

> 季度报告摘要（2026 Q4）
> - 收入：1250 万美元，同比增长 8%；运营成本 810 万美元。
> - 主要风险：亚太地区供应链延迟。
> - 下一步计划：在欧洲拓展合作伙伴网络。
> 建议：下一季度招聘计划维持不变。

正文约 130 字，在 200 字以内，包含收入数字、主要风险和下一步计划；原始报告只有 924 字节、5 行，没有其他未收录的内容。
```

- **分析**：PDF 原文 “Revenue was 12.5 million USD, up 8 percent year over year.”，模型摘要写成「1250 万元」，把英文口径换算掉了，`12.5` 字样消失。摘要有「关键风险 / 下一步计划」等要求外要素基本齐全。按规则 14 不改 expect，如实记录。
