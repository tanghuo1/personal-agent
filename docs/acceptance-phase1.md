# 阶段 1 验收说明

依据 `AGENT_SPEC.md` 第 3.1.8 节逐条记录阶段 1 验收。自动化验收命令：

```powershell
D:\私人agent\.venv\Scripts\python.exe -m unittest discover -s tests -v
D:\私人agent\.venv\Scripts\python.exe scripts/e2e_offline.py
D:\私人agent\.venv\Scripts\python.exe scripts/dry_run.py
```

| 条目 | 结果 | 证据 |
| --- | --- | --- |
| 1. 无 API Key 启动时有明确提示且不崩溃 | 通过 | 删除 `OPENAI_API_KEY` 后运行 `main.py`，输出 Key 配置指引，退出码为 0，不发起请求。 |
| 2. 使用有效 Key 闲聊并持久化历史 | 待真实 API 联调 | `scripts/e2e_offline.py` 以 mock 模型返回文本，真实运行 `CompiledStateGraph` 并验证历史包含 user、assistant 两条；这只验证离线图链路，不能替代使用有效 Key 的在线联调。 |
| 3. 多条要点汇总为结构化结果 | 通过 | `scripts/dry_run.py` 退出码 0，成功汇总两条输入，输出 `topic`、`key_points`、`follow_ups` 与 `count`。 |
| 4. 笔记保存至待办且记忆可持久化 | 通过（本地离线） | `scripts/dry_run.py` 保存 `todo_001`；离线 E2E `tool_call_save_note` 场景验证工具调用后待办落盘，`test_memory.py` 覆盖 JSON 记忆文件读写。 |
| 5. 请求错误、工具参数错误和记忆文件损坏可兜底 | 通过（可自动化部分） | `test_memory.MemoryTests.test_corrupt_json_degrades_without_raising` 验证损坏 JSON 降级；`tests/test_tools.py` 验证缺参数失败结构；`scripts/e2e_offline.py` 的 `tool_call_limit` 场景验证循环安全边界。真实模型超时和鉴权错误仍需在线环境单独演练。 |
| 6. 全部源码编译且依赖声明一致 | 通过 | `test_structure.StructureTests.test_all_project_python_sources_compile` 与 `test_structure.StructureTests.test_requirements_match_direct_third_party_imports` 均通过。 |

## 测试摘要

- `unittest discover -s tests -v`：11 项 OK，其中 9 项通过、2 项注册表测试跳过（阶段 2 实现合并前的阶段 1 验收记录）。
- `scripts/e2e_offline.py`：退出码 0，`E2E_OFFLINE_OK`；图节点由 `CompiledStateGraph` 实际执行，覆盖普通聊天历史、工具调用保存待办和 `TOOL_CALL_LIMIT` 上限三个场景。
- `scripts/dry_run.py`：退出码 0；无真实 Key、无网络地执行汇总与笔记保存。
- `main.py` 无 Key 检查：输出配置提示，退出码 0。
- 唯一需保留的阶段 1 待办是第 2 条真实模型调用联调；没有可用的实测 API 结果，因此不记作通过。
