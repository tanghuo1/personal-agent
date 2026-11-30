"""provider 层自测（规格 4.5 / G1）：本机地址判定与鉴权头优先级。

不联网、不需要真实 API Key，可重复运行；覆盖：

1. ``is_local_base_url``：裸主机与完整 URL 都接受，大小写不敏感，
   ``[::1]`` 与 ``::1`` 等价，形似本机的域名不得误判，非法输入不抛异常；
2. 鉴权头优先级：``caller_id`` 非空 → ``Authorization: Bearer magpie-<caller_id>``；
   ``caller_id`` 为空 → ``Authorization: Bearer <MAGPIE_API_KEY>``；
3. ``get_tool_schemas`` 不再下发隐藏工具（``echo_params``）。

运行：
    .venv/Scripts/python.exe scripts/selfcheck_provider.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

LOCAL_TRUE = (
    "127.0.0.1",
    "localhost",
    "::1",
    "[::1]",
    "127.0.0.1:3425",
    "localhost:3425",
    "http://127.0.0.1:3425/v1",
    "http://localhost:3425/v1",
    "http://[::1]:3425/v1",
    "http://[::1]",
    "http://127.0.0.1",
    "http://localhost",
    "LOCALHOST",
    "http://LOCALHOST",
)

LOCAL_FALSE = (
    "https://api.openai.com/v1",
    "http://10.0.0.5:3425/v1",
    "http://localhost.evil.com/v1",
    "http://127.0.0.1.evil.com/v1",
    "http://notlocalhost/v1",
    "http://[::1].evil.com/v1",
    "",
    "   ",
    "not a url",
    "http://",
    "::1:3425",
)


def _check_local_forms() -> dict[str, object]:
    """校验本机地址的各种写法。"""
    from agent.provider import is_local_base_url

    failures: list[dict[str, object]] = []
    for address in LOCAL_TRUE:
        if is_local_base_url(address) is not True:
            failures.append({"address": address, "expected": True, "actual": False})
    for address in LOCAL_FALSE:
        if is_local_base_url(address) is not False:
            failures.append({"address": address, "expected": False, "actual": True})
    return {
        "checked": len(LOCAL_TRUE) + len(LOCAL_FALSE),
        "failures": failures,
        "ok": not failures,
    }


def _check_auth_priority() -> dict[str, object]:
    """校验鉴权头优先级（caller_id 优先，其次 MAGPIE_API_KEY）。"""
    from agent.provider import gateway_auth_token, gateway_headers

    api_key = "placeholder-key"
    with_caller = gateway_headers("personal-agent", api_key)
    without_caller = gateway_headers("", api_key)
    expectations = {
        "caller_id_header": with_caller.get("Authorization"),
        "caller_id_expected": "Bearer magpie-personal-agent",
        "caller_id_user_agent": with_caller.get("User-Agent"),
        "api_key_header": without_caller.get("Authorization"),
        "api_key_expected": f"Bearer {api_key}",
        "token_with_caller": gateway_auth_token(api_key, "personal-agent"),
        "token_without_caller": gateway_auth_token(api_key, ""),
    }
    ok = (
        expectations["caller_id_header"] == expectations["caller_id_expected"]
        and expectations["api_key_header"] == expectations["api_key_expected"]
        and expectations["token_with_caller"] == "magpie-personal-agent"
        and expectations["token_without_caller"] == api_key
    )
    return {"ok": ok, "detail": expectations}


def _check_hidden_tools() -> dict[str, object]:
    """校验隐藏工具不下发给模型，但仍可直接调用。"""
    from tools.registry import get_handler, get_tool_schemas

    names = [schema["function"]["name"] for schema in get_tool_schemas()]
    handler = get_handler("echo_params")
    ok = "echo_params" not in names and handler is not None
    return {
        "ok": ok,
        "detail": {"schemas": names, "handler_available": handler is not None},
    }


def main() -> int:
    """运行全部自测并输出 JSON 结果。"""
    project_root = str(Path(__file__).resolve().parents[1])
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    results: dict[str, object] = {
        "local_base_url": _check_local_forms(),
        "auth_priority": _check_auth_priority(),
        "hidden_tools": _check_hidden_tools(),
    }
    sections = [value for value in results.values() if isinstance(value, dict)]
    results["ok"] = all(bool(section.get("ok")) for section in sections)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if results["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
