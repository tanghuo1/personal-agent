# 旧版本 DATA_DIR 夹具（规则 16 / B6 / C3）

由仓库根目录的 `scripts/make_datadir_fixture.py` 生成（B6 起共用同一脚本，
不另写第二套）；`generate.py` 只是依次调用它重新生成三份夹具。

| 目录 | 旧版本 tag | CLI 版本 | 内容 |
|---|---|---|---|
| `0.1.13/` | `desktop-v0.1.16` | 0.1.13 | 会话/回合、定时任务、联系人、记忆、通知、对话历史；尚无 actions / mail_queue / file-history 模块 |
| `0.1.16/` | `desktop-v0.1.19` | 0.1.16 | 同上，另有操作记录、发送队列、文件历史 |
| `0.1.22/` | `desktop-v0.1.25` | 0.1.22 | 同上，带操作记录、发送队列、文件历史；尚无 parked_actions 表 |

三份夹具都是固定假数据（`fixture@example.test`、`夹具项目` 等），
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
```

对应的升级链测试在 `cli/tests/test_c3_upgrade_chain.py`（以及 B6 的
`cli/tests/test_b6_upgrade_chain.py`）。
