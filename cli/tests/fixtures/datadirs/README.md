# 旧版本 DATA_DIR 夹具（规则 16 / B6 / C3）

由仓库根目录的 `scripts/make_datadir_fixture.py` 生成（B6 起共用同一脚本，
不另写第二套）；`generate.py` 只是依次调用它重新生成四份夹具。

| 目录 | 旧版本 tag | CLI 版本 | 内容 |
|---|---|---|---|
| `0.1.13/` | `desktop-v0.1.16` | 0.1.13 | 会话/回合、定时任务、联系人、记忆、通知、对话历史；尚无 actions / mail_queue / file-history 模块 |
| `0.1.16/` | `desktop-v0.1.19` | 0.1.16 | 同上，另有操作记录、发送队列、文件历史 |
| `0.1.22/` | `desktop-v0.1.25` | 0.1.22 | 同上，带操作记录、发送队列、文件历史；尚无 parked_actions 表 |
| `0.1.25/` | `desktop-v0.1.28` | 0.1.25 | 同上，另有 parked_actions 表与一条旧版预览的 pending `mail_send` 行（`created_at` 为夹具固定时间、`expires_at` 为 2100 年） |
| `0.1.28/` | `desktop-v0.1.31` | 0.1.28 | 同上，parked_actions 已带 A1 完整列，含一条 pending `calendar_add` 行（`expires_at` 为 2100 年），用于验证 `original_params` / `edit_count` / `edited_at` 迁移 |
| `0.1.35/` | `desktop-v0.1.35` | 0.1.31（按任务书目录名 `0.1.35`） | 同上，含一条预览 `version: 3` 的 pending `mail_send` 行（`expires_at` 为 2100 年），用于验证 A3 预览版本 4 升级 |

六份夹具都是固定假数据（`fixture@example.test`、`夹具项目` 等），
不含任何真实密钥、token、端口文件或日志。生成时脚本会在临时
`git worktree` 中启动旧版本 daemon 创建目录与数据库，最后自动移除
worktree 与临时目录。

重新生成（在仓库根执行）：

```bash
.venv/Scripts/python.exe cli/tests/fixtures/datadirs/generate.py
# 等价于分别运行：
.venv/Scripts/python.exe scripts/make_datadir_fixture.py \
    --tag desktop-v0.1.16 --out cli/tests/fixtures/datadirs/0.1.13
.venv/Scripts/python.exe scripts/make_datadir_fixture.py \
    --tag desktop-v0.1.19 --out cli/tests/fixtures/datadirs/0.1.16
.venv/Scripts/python.exe scripts/make_datadir_fixture.py \
    --tag desktop-v0.1.25 --out cli/tests/fixtures/datadirs/0.1.22
.venv/Scripts/python.exe scripts/make_datadir_fixture.py \
    --tag desktop-v0.1.28 --out cli/tests/fixtures/datadirs/0.1.25
.venv/Scripts/python.exe scripts/make_datadir_fixture.py \
    --tag desktop-v0.1.31 --out cli/tests/fixtures/datadirs/0.1.28
.venv/Scripts/python.exe scripts/make_datadir_fixture.py \
    --tag desktop-v0.1.35 --version 0.1.35 --parked-mail --out cli/tests/fixtures/datadirs/0.1.35
```

对应的升级链测试在 `cli/tests/test_c3_upgrade_chain.py`（以及 B6 的
`cli/tests/test_b6_upgrade_chain.py`）。
