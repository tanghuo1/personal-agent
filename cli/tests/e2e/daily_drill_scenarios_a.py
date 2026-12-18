"""daily_drill.py 场景 1-13（从主脚本拆出）。"""

from __future__ import annotations

from daily_drill_harness import (
    ActiveTurn,
    Any,
    Callable,
    Connection,
    EventHub,
    MAX_REPLAY_EVENTS,
    Path,
    Runtime,
    SimpleNamespace,
    SnapshotGuard,
    Store,
    _AlwaysToolChat,
    _ScriptedChat,
    _invoke,
    _message,
    _offline,
    _tool_call,
    _turn_end_event,
    _wait_turn,
    asyncio,
    commands,
    config,
    contextlib,
    file_tools,
    graph,
    json,
    mail_tools,
    memory,
    mock,
    os,
    protocol,
    registry,
    scenario_env,
    shell_tool,
    skills,
    tempfile,
    threading,
    time,
)


def scenario_plain_chat(root: Path) -> str:
    """1. 纯文本回复入历史。"""
    with scenario_env(root):
        chat = _ScriptedChat([_message("你好，我在。")])
        with _offline(chat):
            reply = graph.run_agent("你好")
        history = memory.load_history(10)
    assert reply == "你好，我在。", reply
    assert [item["role"] for item in history] == ["user", "assistant"], history
    assert history[0]["content"] == "你好"
    assert history[1]["content"] == reply
    return "reply + 2 history entries"


def scenario_tool_roundtrip(root: Path) -> str:
    """2. tool_calls 执行并回传（role: tool）。"""
    executed: list[str] = []
    original = graph._execute_tool

    def spy(name: str, params: dict, *args: Any, **kwargs: Any) -> dict:
        executed.append(name)
        return original(name, params, *args, **kwargs)

    chat = _ScriptedChat(
        [
            _message(tool_calls=[_tool_call("add_todo", {"text": "明天三点开会"}, "c1")]),
            _message("已记下。"),
        ]
    )
    with scenario_env(root):
        with _offline(chat), mock.patch.object(graph, "_execute_tool", side_effect=spy):
            result = _invoke("记一条待办")
        todos = memory.load_todos()
    assert executed == ["add_todo"], executed
    assert result["tool_results"][0]["result"]["ok"] is True
    followup = chat.calls[1]
    tool_message = next(item for item in followup if item.get("role") == "tool")
    assert tool_message["tool_call_id"] == "c1"
    assert result["reply"] == "已记下。" and len(todos) == 1
    return "add_todo executed, role:tool roundtrip"


def scenario_unknown_tool(root: Path) -> str:
    """3. 未知工具名兜底。"""
    chat = _ScriptedChat(
        [
            _message(tool_calls=[_tool_call("no_such_tool", {"x": 1}, "c-unknown")]),
            _message("该工具不可用，我直接回答。"),
        ]
    )
    with scenario_env(root):
        with _offline(chat):
            result = _invoke("试试未知工具")
    tool_result = result["tool_results"][0]["result"]
    assert tool_result["ok"] is False
    assert "未知工具" in tool_result["message"]
    assert result["reply"] == "该工具不可用，我直接回答。"
    return tool_result["message"]


def scenario_bad_tool_json(root: Path) -> str:
    """4. 参数 JSON 损坏兜底。"""
    chat = _ScriptedChat(
        [
            _message(tool_calls=[_tool_call("add_todo", "{not-json", "c-bad")]),
            _message("参数有问题，请再说一次。"),
        ]
    )
    with scenario_env(root):
        with _offline(chat):
            result = _invoke("记一条坏参数")
    tool_result = result["tool_results"][0]["result"]
    assert tool_result["ok"] is False
    assert "JSON 解析失败" in tool_result["message"]
    assert result["reply"] == "参数有问题，请再说一次。"
    return tool_result["message"]


def scenario_tool_call_limit(root: Path) -> str:
    """5. TOOL_CALL_LIMIT 防死循环。"""
    chat = _AlwaysToolChat("add_todo")
    with scenario_env(root, TOOL_CALL_LIMIT=2):
        with _offline(chat):
            result = _invoke("无限循环测试")
        todos = memory.load_todos()
    assert len(result["tool_results"]) == 2, result["tool_results"]
    assert result["reply"], "达到上限后仍应给出兜底回复"
    # limit=2：2 次工具调用 + 2 次模型调用（最后一轮触发预算收尾），不会再涨。
    assert chat.calls <= 4, chat.calls
    assert len(todos) == 2
    return f"executions=2 model_calls={chat.calls}"


def scenario_workdir_and_absolute_write(root: Path) -> str:
    """6. 系统提示注入工作目录绝对路径 + write_file 返回绝对路径。"""
    sandbox = root / "workspace"
    sandbox.mkdir(parents=True)
    with scenario_env(root), mock.patch.object(config, "PROJECT_ROOT", sandbox):
        prompt = graph._build_system_prompt({}, [], [], permission_mode="auto")
        written = file_tools.write_file({"path": "reports/tools-audit.md", "content": "hello"})
    target = Path(str(written["data"]["path"]))
    assert str(sandbox) in prompt, prompt
    assert written["ok"] is True and target.is_absolute()
    assert target.is_file() and target.read_text(encoding="utf-8") == "hello"
    assert str(target) == written["data"]["path"]
    return f"prompt has {sandbox}; write path={target.name} absolute"


def scenario_auto_dangerous_confirmation(root: Path) -> str:
    """7. auto 模式 rd /s 返回 needs_confirmation 不执行。"""
    with scenario_env(root, PERMISSION_MODE="auto"):
        denied = registry.check_tool_permission(
            "run_shell", {"command": r"rd /s /q C:\x"}, permission_mode="auto"
        )
        direct = shell_tool.run_shell({"command": r"rd /s /q C:\definitely-not-executed"})
    assert denied is not None
    assert denied["data"]["needs_confirmation"] is True
    assert denied["data"]["permission_blocked"] == "dangerous_command"
    assert direct["ok"] is False
    assert direct["data"]["needs_confirmation"] is True
    assert direct["data"]["side_effect_state"] == "none"
    return "gate + direct handler both require confirmation"


def scenario_auto_checkpoint(root: Path) -> str:
    """8. 破坏性操作前自动建 checkpoint，并写入工具结果提示。"""
    data_dir = root / "daemon"
    store = Store(data_dir)
    events = EventHub(store)
    runtime = Runtime(store, events, data_dir=data_dir)
    try:
        store.upsert_session("s-cp", model="m")
        active = ActiveTurn("turn-cp", "req-cp", "s-cp", threading.Event())
        guard = SnapshotGuard()
        runtime._tool_event(
            active,
            "tool_start",
            {"name": "run_shell", "params": {"command": r"rd /s /q C:\temp\x"}, "callId": "c-cp"},
            guard=guard,
        )
        checkpoints = store.list_checkpoints("s-cp")
        assert len(checkpoints) == 1, checkpoints
        assert checkpoints[0]["label"].startswith("auto:")
        starts = [e for e in store.list_events("s-cp", 0) if e["name"] == "tool.start"]
        assert starts and starts[-1]["data"]["checkpoint"]["id"] == checkpoints[0]["id"]
        result = {"ok": True, "data": {}, "message": "done"}
        runtime._tool_event(
            active,
            "tool_end",
            {"name": "run_shell", "callId": "c-cp", "result": result},
            guard=guard,
        )
        assert "已自动创建快照" in result["data"]["checkpoint_notice"]
        # 同一轮第二处破坏性操作不再重复建检查点。
        runtime._tool_event(
            active,
            "tool_start",
            {"name": "run_shell", "params": {"command": r"del /f /s /q C:\x"}, "callId": "c-cp2"},
            guard=guard,
        )
        assert len(store.list_checkpoints("s-cp")) == 1
    finally:
        runtime.close()
    return f"checkpoint={checkpoints[0]['label']}"


def scenario_history_append(root: Path) -> str:
    """9. history.json 纯追加（次轮前缀字节不变）。"""
    with scenario_env(root):
        chat = _ScriptedChat([_message("第一轮回复"), _message("第二轮回复")])
        with _offline(chat):
            graph.run_agent("第一轮")
            history_file = config.get_settings().history_file
            first_bytes = history_file.read_bytes()
            graph.run_agent("第二轮")
            second_bytes = history_file.read_bytes()
    first_entries = [
        json.loads(line)
        for line in first_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]
    second_entries = [
        json.loads(line)
        for line in second_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]
    assert second_entries[: len(first_entries)] == first_entries
    # JSONL 追加式存储：第二轮必须逐字节保留第一轮的全部内容。
    assert second_bytes.startswith(first_bytes), "次轮改写了已有历史字节"
    return f"prefix_bytes={len(first_bytes)} entries {len(first_entries)}->{len(second_entries)}"


def scenario_skill_once(root: Path) -> str:
    """10. 技能正文一轮只注入 1 次。"""
    body = "UNIQUE_SKILL_BODY_7f3a"
    skill = skills.Skill(
        name="demo",
        description="演示",
        body=body,
        path=Path("skills/demo/SKILL.md"),
        source="project",
    )
    with scenario_env(root), mock.patch.object(
        skills, "scan_skills", return_value=skills.SkillScan()
    ):
        skills.clear_staged_skill()
        skills.stage_skill(skill)
        first = skills.prompt_additions()
        second = skills.prompt_additions()
        skills.begin_input_line()
        third = skills.prompt_additions()
        skills.clear_staged_skill()
    assert body in first, first
    assert body not in second, second
    assert body not in third, third
    return "first injection only"


def scenario_template_conflict(root: Path) -> str:
    """11. 模板与内置命令撞名标记。"""
    prompts = root / "prompts"
    prompts.mkdir()
    (prompts / "memory.md").write_text("# memory\n\n模板正文\n", encoding="utf-8")
    (prompts / "normal.md").write_text("# normal\n\n普通模板\n", encoding="utf-8")
    scan = skills.scan_prompts(roots=[("project", prompts)], reserved_names={"memory"})
    memory_template = scan.find("memory")
    normal_template = scan.find("normal")
    assert memory_template is not None and memory_template.conflicts_with_builtin
    assert normal_template is not None and not normal_template.conflicts_with_builtin
    assert any("内置命令" in message and "memory" in message for message in scan.warnings)
    user_dir = root / "user-prompts"
    user_dir.mkdir()
    with (
        mock.patch.object(skills, "project_prompts_dir", return_value=prompts),
        mock.patch.object(skills, "user_prompts_dir", return_value=user_dir),
        mock.patch.object(commands, "sync_completion_entries", return_value=[]),
    ):
        output = commands.cmd_prompts(commands.CommandContext()).output
    assert "/memory" in output and "不会生效" in output, output
    return "conflict flag + /prompts marker"


def scenario_mcp_hang(root: Path) -> str:
    """12. MCP initialize 卡死 → degraded 不影响其他 server。"""
    import agent.mcp_bridge as mcp_bridge

    class FakeSession:
        def __init__(self, read: Any, write: Any) -> None:
            self.name = str(read)

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def initialize(self) -> None:
            if self.name == "hang":
                await asyncio.sleep(5)

        async def list_tools(self) -> Any:
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="ping",
                        description="ping tool",
                        inputSchema={"type": "object", "properties": {}},
                    )
                ]
            )

        async def list_prompts(self) -> Any:
            return SimpleNamespace(prompts=[])

    async def fake_open_transport(connection: Any, stack: Any) -> tuple[str, str]:
        return connection.name, connection.name

    fake_sdk = SimpleNamespace(ClientSession=FakeSession)
    config_file = root / "mcp.json"
    config_file.write_text("{}", encoding="utf-8")
    with (
        mock.patch.object(mcp_bridge, "_mcp_sdk", return_value=fake_sdk),
        mock.patch.object(
            mcp_bridge,
            "load_mcp_config",
            return_value={
                "servers": [
                    {"name": "hang", "command": "fake"},
                    {"name": "good", "command": "fake"},
                ]
            },
        ),
        mock.patch.object(mcp_bridge.config, "mcp_enabled", return_value=True),
        mock.patch.object(
            mcp_bridge.config, "get_mcp_connect_timeout", return_value=0.2
        ),
        mock.patch.object(
            mcp_bridge._ServerConnection,
            "_open_transport",
            fake_open_transport,
        ),
    ):
        with mock.patch.dict(mcp_bridge._CONNECTIONS, clear=True):
            mcp_bridge._INITIALIZED = False
            status = mcp_bridge._init_mcp(config_file)
            connections = list(mcp_bridge._CONNECTIONS.values())
            for connection in connections:
                if connection.status == "online":
                    mcp_bridge._unregister_server_tools(connection)
            mcp_bridge.shutdown_mcp()
            mcp_bridge._CONNECTIONS.clear()
            mcp_bridge._INITIALIZED = False
    statuses = {server["name"]: server["status"] for server in status["servers"]}
    assert statuses == {"hang": "degraded", "good": "online"}, statuses
    assert status["tool_count"] == 1, status
    assert any("hang" in error for error in status["errors"]), status
    return f"statuses={statuses} tool_count=1"


def scenario_event_truncated(root: Path) -> str:
    """13. 事件订阅 truncatedBeforeSeq。"""
    store = Store(root / "daemon")
    store.upsert_session("s-ev", model="m")
    total = MAX_REPLAY_EVENTS + 500
    rows = [
        (
            "s-ev",
            seq,
            "turn-seed",
            protocol.EVENT_ASSISTANT_DELTA,
            float(seq),
            json.dumps({"text": "x"}, ensure_ascii=False),
        )
        for seq in range(1, total + 1)
    ]
    with store._connection() as connection:  # noqa: SLF001 - 测试种子数据
        connection.executemany(
            "INSERT INTO events(session_id, seq, turn_id, name, ts, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
    events = EventHub(store)
    daemon_stub = SimpleNamespace(
        store=store,
        events=events,
        runtime=SimpleNamespace(is_streaming=lambda _sid: False),
        approvals=SimpleNamespace(pending=lambda _sid: []),
    )

    async def run() -> tuple[dict[str, Any], int]:
        connection = Connection(daemon_stub, object())  # type: ignore[arg-type]
        try:
            connection.subscribe("s-ev", 0)
            snapshot = connection.outgoing.get_nowait()
            count = 1
            while not connection.outgoing.empty():
                connection.outgoing.get_nowait()
                count += 1
            return snapshot, count
        finally:
            connection.close_subscriptions()

    snapshot, count = asyncio.run(run())
    expected_first = total - MAX_REPLAY_EVENTS + 1
    assert snapshot["truncatedBeforeSeq"] == expected_first, snapshot
    assert snapshot["lastSeq"] == total
    assert count == 1 + MAX_REPLAY_EVENTS, count
    return f"truncatedBeforeSeq={expected_first} replay={MAX_REPLAY_EVENTS}"

