"""把 .env 里 MAIL_ACCOUNTS 的明文密码迁移进系统凭据库（任务书 S4）。

用法（在仓库根目录）::

    .venv/Scripts/python.exe scripts/migrate_secrets.py [.env 路径]

行为：
- 只读取 ``.env``，**不会直接修改它**；
- 把每个邮箱账号的明文密码写入 keyring（service ``personal-agent``，
  username ``mail/<账号名>``），并把密码字段替换成 ``secret://mail/<账号名>``；
- 在输入文件同目录生成 ``<原文件名>.migrated``（如 ``.env.migrated``）；
- 打印替换说明，由用户自行核对后替换 ``.env``。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI_DIR = ROOT / "cli"
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from agent import secrets as secret_store  # noqa: E402

PASSWORD_KEYS: tuple[str, ...] = (
    "password",
    "pass",
    "passwd",
    "auth_code",
    "authorization_code",
)
SECRET_PREFIX = "secret://"
MAIL_PREFIX = "secret://mail/"


def _split_line_ending(line: str) -> tuple[str, str]:
    """拆出行尾换行符（保留原始换行风格）。"""
    body = line.rstrip("\r\n")
    return body, line[len(body) :]


def _account_name(item: dict, index: int) -> str:
    """取账号名：优先 name，其次 user，都缺失时用序号兜底。"""
    for key in ("name", "user"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"account{index + 1}"


def migrate_env(env_path: Path) -> tuple[Path, list[str]]:
    """迁移一个 .env 文件，返回 (生成的文件路径, 迁移的 ref 列表)。

    不修改原文件；任何密码写入 keyring 失败时抛 RuntimeError，且不生成新文件。
    """
    env_path = Path(env_path)
    text = env_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    refs: list[str] = []
    found = False

    for index, raw_line in enumerate(lines):
        body, newline = _split_line_ending(raw_line)
        stripped = body.lstrip()
        prefix = ""
        if stripped.startswith("export "):
            prefix = "export "
            stripped = stripped[len("export ") :]
        if not stripped.startswith("MAIL_ACCOUNTS="):
            continue
        found = True
        indent = body[: len(body) - len(stripped)]
        value_text = stripped.partition("=")[2].strip()
        quote = ""
        if (
            len(value_text) >= 2
            and value_text[0] == value_text[-1]
            and value_text[0] in ("'", '"')
        ):
            quote = value_text[0]
            value_text = value_text[1:-1]
        if not value_text:
            continue
        try:
            payload = json.loads(value_text)
        except ValueError as exc:
            raise RuntimeError(f"MAIL_ACCOUNTS 不是合法 JSON：{exc}") from exc
        if isinstance(payload, dict):
            items: list = [payload]
        elif isinstance(payload, list):
            items = payload
        else:
            raise RuntimeError("MAIL_ACCOUNTS 应为 JSON 数组或对象")

        changed = False
        for item_index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            key = None
            for candidate in PASSWORD_KEYS:
                if isinstance(item.get(candidate), str):
                    key = candidate
                    break
            if key is None:
                continue
            password = item[key]
            if not password or password.startswith(SECRET_PREFIX):
                continue
            name = _account_name(item, item_index)
            ref = f"{MAIL_PREFIX}{name}"
            if not secret_store.set_secret(ref, password):
                raise RuntimeError(f"无法把凭据 {ref} 写入系统凭据库")
            item[key] = ref
            refs.append(ref)
            changed = True

        if changed:
            new_value = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
            if quote:
                new_value = f"{quote}{new_value}{quote}"
            lines[index] = (
                f"{indent}{prefix}MAIL_ACCOUNTS={new_value}{newline}"
            )

    if not found:
        raise RuntimeError(f"未在 {env_path} 中找到 MAIL_ACCOUNTS")

    out_path = env_path.with_name(env_path.name + ".migrated")
    out_path.write_text("".join(lines), encoding="utf-8")
    return out_path, refs


def main(argv: list[str] | None = None) -> int:
    """命令行入口：迁移 .env 并打印替换说明。"""
    args = list(sys.argv[1:] if argv is None else argv)
    env_path = Path(args[0]) if args else ROOT / ".env"
    if not env_path.is_file():
        print(f"未找到配置文件：{env_path}")
        return 1
    try:
        out_path, refs = migrate_env(env_path)
    except Exception as exc:  # noqa: BLE001 - 命令行给出可读错误
        print(f"迁移失败：{exc}")
        return 1

    print(f"已生成：{out_path}（原文件 {env_path} 未做任何修改）")
    if refs:
        print("已写入系统凭据库的名称：")
        for ref in refs:
            print(f"  - {ref}")
    else:
        print("未发现需要迁移的明文密码（MAIL_ACCOUNTS 可能为空或已使用 secret://）。")
    print("")
    print("替换说明（请先核对 .env.migrated 内容）：")
    print(f"  1. 备份原配置：cp \"{env_path}\" \"{env_path}.bak\"")
    print(f"  2. 用新配置替换：mv \"{out_path}\" \"{env_path}\"")
    print("  3. 重启 CLI；密码字段现在是 secret:// 引用，会从系统凭据库读取。")
    print("  4. 确认无误后可删除 .env.bak（注意里面含旧明文密码，请安全删除）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
