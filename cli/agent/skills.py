"""技能目录（Skills）与提示词模板加载（MASTER-PLAN 2026-12-01 §4.1、§5 P1 #9/#10）。

职责：
- **技能扫描**：项目 ``skills/<name>/SKILL.md`` 优先，其次用户目录
  ``%APPDATA%/personal-agent/skills/<name>/SKILL.md``；同名冲突保留项目版本并
  记录 warning（留给后续 UI 的警告树展示）。目录可缺省，缺省即没有技能。
- **frontmatter 解析**：只认 ``---`` 分隔块里的 ``key: value``，不引入 pyyaml；
  任何解析/读取失败都跳过该条目并 WARNING，不影响启动。
- **模型可见性**：:func:`prompt_additions` 生成 ``[可用技能]`` 段（名称 + 描述）
  与一次性加载的技能正文。内核 ``agent/graph.py`` 本阶段不提供系统提示扩展点，
  因此由 :func:`install_system_prompt_hook` 在运行期包装
  ``graph._build_system_prompt``（不改动其源码）；一次性状态由
  :func:`begin_input_line` 在下一行输入时清空。
- **提示词模板**：``prompts/*.md`` 映射为 ``/文件名`` 斜杠命令，正文里的
  ``$ARGUMENTS`` 替换为参数；没有占位符时把参数追加到末尾。

本模块不做终端 I/O：只读文件、只写日志，可脱机单测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import config
from .logging_setup import get_logger

logger = get_logger("agent.skills")

__all__ = [
    "FrontmatterError",
    "PromptScan",
    "PromptTemplate",
    "Skill",
    "SkillScan",
    "begin_input_line",
    "clear_staged_skill",
    "default_prompt_roots",
    "default_skill_roots",
    "find_prompt",
    "find_skill",
    "get_skill",
    "install_system_prompt_hook",
    "parse_frontmatter",
    "pending_skill_name",
    "project_prompts_dir",
    "project_skills_dir",
    "prompt_additions",
    "prompt_command_entries",
    "render_prompt",
    "scan_prompts",
    "scan_skills",
    "skill_command_entries",
    "stage_skill",
    "system_prompt_hook_installed",
    "uninstall_system_prompt_hook",
    "user_prompts_dir",
    "user_skills_dir",
]

SKILL_FILENAME = "SKILL.md"
SKILL_DIRNAME = "skills"
PROMPT_DIRNAME = "prompts"
FRONTMATTER_DELIM = "---"

# 技能名 / 模板名（即斜杠命令名）允许的字符：小写字母、数字、``.`` ``-`` ``_``。
# 大写统一按小写处理（命令表大小写不敏感）。
_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")
_FRONTMATTER_KEY = re.compile(r"[A-Za-z0-9_.-]+\Z")

# 模型侧提示的篇幅控制：最多列出的技能数、单条描述的最大字符数。
_MAX_SKILLS_IN_PROMPT = 8
_MAX_DESCRIPTION_IN_PROMPT = 120
_MAX_TEMPLATE_DESCRIPTION = 80

# 模板 frontmatter 允许的键；出现其它键时按“正文含 --- 分隔线”处理，不吞正文。
_PROMPT_FRONTMATTER_KEYS = {"name", "description", "title", "arguments"}


class FrontmatterError(ValueError):
    """frontmatter 格式非法（缺结束分隔符、非 ``key: value`` 行等）。"""


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
def project_skills_dir() -> Path:
    """项目技能目录：``<项目根>/skills``。"""
    return config.PROJECT_ROOT / SKILL_DIRNAME


def user_skills_dir() -> Path:
    """用户技能目录：``%APPDATA%/personal-agent/skills``。"""
    return config.app_data_dir() / SKILL_DIRNAME


def project_prompts_dir() -> Path:
    """项目提示词目录：``<项目根>/prompts``。"""
    return config.PROJECT_ROOT / PROMPT_DIRNAME


def user_prompts_dir() -> Path:
    """用户提示词目录：``%APPDATA%/personal-agent/prompts``。"""
    return config.app_data_dir() / PROMPT_DIRNAME


def default_skill_roots() -> list[tuple[str, Path]]:
    """技能扫描根目录（按优先级：项目 → 用户）。"""
    return [("project", project_skills_dir()), ("user", user_skills_dir())]


def default_prompt_roots() -> list[tuple[str, Path]]:
    """模板扫描根目录（按优先级：项目 → 用户）。"""
    return [("project", project_prompts_dir()), ("user", user_prompts_dir())]


# ---------------------------------------------------------------------------
# frontmatter（不用 pyyaml，只解析 key: value）
# ---------------------------------------------------------------------------
def _normalize(text: str) -> str:
    """统一换行符并去掉 BOM，避免 Windows 文件解析出 ``\\ufeff---``。"""
    return str(text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _unquote(value: str) -> str:
    """去掉值两侧的成对引号。"""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 ``---`` 分隔的 YAML frontmatter。

    参数：text 为文件全文。
    返回：``(字段字典, 正文)``；没有 frontmatter 时返回 ``({}, 原文)``。
    异常：frontmatter 起始但缺少结束分隔符、或出现无法解析的行时抛
    :class:`FrontmatterError`（调用方跳过该条目并 WARNING）。
    """
    normalized = _normalize(text)
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != FRONTMATTER_DELIM:
        return {}, normalized

    end = -1
    for index in range(1, len(lines)):
        if lines[index].strip() == FRONTMATTER_DELIM:
            end = index
            break
    if end < 0:
        raise FrontmatterError("frontmatter 缺少结束分隔符 ---")

    fields: dict[str, str] = {}
    for raw in lines[1:end]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if raw[:1].isspace() or line.startswith("- "):
            # YAML 的嵌套/列表值本阶段不支持：跳过，不影响 name/description。
            logger.debug("frontmatter 跳过不支持的嵌套行：%s", line)
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or not key or not _FRONTMATTER_KEY.match(key):
            raise FrontmatterError(f"无法解析的 frontmatter 行：{line}")
        fields[key.lower()] = _unquote(value.strip())

    body = "\n".join(lines[end + 1 :]).strip("\n")
    return fields, body


def _read_text(path: Path) -> str:
    """读取文本文件（UTF-8，忽略 BOM）；失败抛 ``OSError``。"""
    return path.read_text(encoding="utf-8-sig")


# ---------------------------------------------------------------------------
# 技能
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Skill:
    """一个技能条目（``skills/<name>/SKILL.md``）。

    属性：
        name: 技能名（frontmatter ``name``，缺省取目录名）；
        description: 一行描述，来自 frontmatter；
        body: SKILL.md 正文（frontmatter 之后的部分）；
        path: SKILL.md 路径；
        source: 来源标记（``project`` / ``user``）。
    """

    name: str
    description: str
    body: str
    path: Path
    source: str = "project"

    @property
    def source_label(self) -> str:
        """来源的中文展示名。"""
        return "项目" if self.source == "project" else "用户"

    def prompt_line(self) -> str:
        """模型侧提示里的一行（名称 + 描述）。"""
        description = " ".join(self.description.split())
        if len(description) > _MAX_DESCRIPTION_IN_PROMPT:
            description = description[: _MAX_DESCRIPTION_IN_PROMPT - 1] + "…"
        return f"- {self.name}：{description}" if description else f"- {self.name}"


@dataclass
class SkillScan:
    """技能扫描结果：可用技能 + 警告（同名冲突、坏文件等）。"""

    skills: list[Skill] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def names(self) -> list[str]:
        """按扫描顺序返回技能名。"""
        return [skill.name for skill in self.skills]

    def find(self, name: str) -> Skill | None:
        """按名查找：先精确命中，再不区分大小写（casefold）。

        参数：name 为技能名，允许带前导斜杠。
        返回：命中的技能；都没命中时返回 ``None``。
        说明：扫描时技能名已统一小写，精确命中优先只为保持“同名同大小写”
              的确定性；casefold 让 ``Example`` / ``EXAMPLE`` 都能命中 ``example``。
        """
        target = str(name or "").strip().lstrip("/")
        if not target:
            return None
        for skill in self.skills:
            if skill.name == target:
                return skill
        folded = target.casefold()
        for skill in self.skills:
            if skill.name.casefold() == folded:
                return skill
        return None


def _valid_name(name: str) -> bool:
    return bool(_NAME_PATTERN.match(name))


def _physical_root(root: Path) -> Path:
    """把扫描根归一成可用于去重比较的物理路径。

    ``resolve()`` 能抹平 ``..``、大小写差异与符号链接；路径不存在时（Windows 上
    解析卷标失败等）退回 ``absolute()``，再不济直接用原值：解析失败不得打断扫描。

    参数：root 为扫描根目录。
    返回：归一后的绝对路径（仅用于比较，不用于读文件）。
    """
    try:
        return root.resolve()
    except (OSError, RuntimeError):
        try:
            return root.absolute()
        except (OSError, RuntimeError):  # pragma: no cover - 极度异常路径
            return root


def scan_skills(roots: Sequence[tuple[str, Path]] | None = None) -> SkillScan:
    """扫描技能目录，项目优先、用户目录兜底。

    参数：roots 为可选的 ``[(来源标记, 目录), ...]``（按优先级排列），
    省略时用 :func:`default_skill_roots`。
    返回：:class:`SkillScan`。任何单个技能的解析/读取失败只记 warning 并跳过。
    去重：两个扫描根解析到同一物理目录时只扫一次（打包态项目根与用户根可能重合），
    否则同名文件会被误判为「项目/用户两份」并产生重复告警。
    """
    result = SkillScan()
    seen: dict[str, Skill] = {}
    scanned_roots: set[Path] = set()
    for source, root in list(roots) if roots is not None else default_skill_roots():
        directory = Path(root)
        physical = _physical_root(directory)
        if physical in scanned_roots:
            logger.debug("技能目录与更高优先级目录是同一路径，跳过：%s（%s）", directory, source)
            continue
        try:
            if not directory.is_dir():
                logger.debug("技能目录不存在，跳过：%s", directory)
                continue
            entries = sorted(directory.iterdir(), key=lambda item: item.name.lower())
        except OSError as exc:
            message = f"读取技能目录失败：{directory}（{exc}）"
            logger.warning(message)
            result.warnings.append(message)
            continue
        scanned_roots.add(physical)

        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError as exc:  # 权限/链接异常
                logger.warning("检查技能目录项失败：%s（%s）", entry, exc)
                continue
            skill = _load_skill(entry, source, result.warnings)
            if skill is None:
                continue
            key = skill.name.lower()
            if key in seen:
                prior = seen[key]
                message = (
                    f"技能 {skill.name} 在{prior.source_label}目录与{skill.source_label}目录"
                    f"均存在；按项目优先使用 {prior.path}，已忽略 {skill.path}"
                )
                logger.warning(message)
                result.warnings.append(message)
                continue
            seen[key] = skill
            result.skills.append(skill)
    return result


def _load_skill(directory: Path, source: str, warnings: list[str]) -> Skill | None:
    """加载单个技能目录下的 ``SKILL.md``；失败返回 ``None`` 并记录 warning。"""
    path = directory / SKILL_FILENAME
    try:
        if not path.is_file():
            logger.debug("技能目录缺少 %s，跳过：%s", SKILL_FILENAME, directory)
            return None
        text = _read_text(path)
    except OSError as exc:
        message = f"读取技能文件失败：{path}（{exc}）"
        logger.warning(message)
        warnings.append(message)
        return None

    try:
        fields, body = parse_frontmatter(text)
    except FrontmatterError as exc:
        message = f"技能 frontmatter 解析失败，已跳过：{path}（{exc}）"
        logger.warning(message)
        warnings.append(message)
        return None
    except Exception as exc:  # noqa: BLE001 - 单个坏文件不影响扫描
        message = f"技能文件解析异常，已跳过：{path}（{exc}）"
        logger.warning(message)
        warnings.append(message)
        return None

    name = str(fields.get("name") or directory.name).strip()
    if not _valid_name(name.lower()):
        message = f"技能名不合法，已跳过：{path}（name={name!r}，只允许字母数字与 . - _）"
        logger.warning(message)
        warnings.append(message)
        return None
    if not body.strip():
        message = f"技能正文为空，已跳过：{path}"
        logger.warning(message)
        warnings.append(message)
        return None

    return Skill(
        name=name.lower(),
        description=str(fields.get("description") or "").strip(),
        body=body.strip(),
        path=path,
        source=source,
    )


def find_skill(name: str, scan: SkillScan | None = None) -> Skill | None:
    """按名查找技能（大小写不敏感），省略 scan 时重新扫描。"""
    return (scan or scan_skills()).find(name)


def get_skill(name: str) -> dict[str, Any] | None:
    """按名读取单个技能的完整内容（供 ``load_skill`` 工具使用）。

    参数：name 为技能名（大小写不敏感，允许 ``/skill:`` 形式的前导斜杠）。
    返回：``{"name", "description", "body", "source", "path"}`` 字典；
          技能名非法、技能不存在或扫描/读取失败时返回 ``None``。
    说明：复用 :func:`scan_skills` 的目录优先级与 frontmatter 解析，不重复实现；
          任何异常都吞掉（技能是增强项，不能打断工具分发）。
    """
    if not isinstance(name, str):
        return None
    target = name.strip().lstrip("/")
    if target.lower().startswith("skill:"):
        # 容忍用户抄来的 ``/skill:<名称>`` 写法。
        target = target[len("skill:") :].strip()
    if not target or not _valid_name(target.lower()):
        logger.debug("技能名非法，忽略：%r", name)
        return None
    try:
        skill = find_skill(target)
    except Exception as exc:  # noqa: BLE001 - 扫描异常不抛给工具层
        logger.warning("读取技能 %s 失败：%s", target, exc)
        return None
    if skill is None:
        logger.debug("技能不存在：%s", target)
        return None
    return {
        "name": skill.name,
        "description": skill.description,
        "body": skill.body,
        "source": skill.source,
        "path": str(skill.path),
    }


# ---------------------------------------------------------------------------
# 提示词模板
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PromptTemplate:
    """一个提示词模板（``prompts/<名>.md`` → ``/<名>`` 斜杠命令）。"""

    name: str
    description: str
    body: str
    path: Path
    source: str = "project"
    conflicts_with_builtin: bool = False

    @property
    def source_label(self) -> str:
        """来源的中文展示名。"""
        return "项目" if self.source == "project" else "用户"


@dataclass
class PromptScan:
    """模板扫描结果：可用模板 + 警告。"""

    templates: list[PromptTemplate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def names(self) -> list[str]:
        """按扫描顺序返回模板名（即命令名）。"""
        return [template.name for template in self.templates]

    def find(self, name: str) -> PromptTemplate | None:
        """按名查找（大小写不敏感；接受带前导斜杠的写法）。"""
        target = str(name or "").strip().lstrip("/").lower()
        for template in self.templates:
            if template.name == target:
                return template
        return None


def scan_prompts(
    roots: Sequence[tuple[str, Path]] | None = None,
    *,
    reserved_names: Iterable[str] | None = None,
) -> PromptScan:
    """扫描 ``prompts/*.md``，项目目录优先，用户目录兜底。

    去重规则同 :func:`scan_skills`：两个根指向同一物理目录时只扫一次。
    ``reserved_names`` 为内置命令名（大小写不敏感），命中的模板仍保留在
    ``templates`` 中，但标记 ``conflicts_with_builtin=True`` 并追加一条 warning，
    说明内置命令优先、该模板不会生效。
    """
    result = PromptScan()
    reserved = {
        str(name).strip().lower()
        for name in (reserved_names or ())
        if str(name).strip()
    }
    seen: dict[str, PromptTemplate] = {}
    scanned_roots: set[Path] = set()
    for source, root in list(roots) if roots is not None else default_prompt_roots():
        directory = Path(root)
        physical = _physical_root(directory)
        if physical in scanned_roots:
            logger.debug("模板目录与更高优先级目录是同一路径，跳过：%s（%s）", directory, source)
            continue
        try:
            if not directory.is_dir():
                logger.debug("模板目录不存在，跳过：%s", directory)
                continue
            files = sorted(directory.glob("*.md"), key=lambda item: item.name.lower())
        except OSError as exc:
            message = f"读取模板目录失败：{directory}（{exc}）"
            logger.warning(message)
            result.warnings.append(message)
            continue
        scanned_roots.add(physical)

        for path in files:
            template = _load_prompt(path, source, result.warnings)
            if template is None:
                continue
            if template.name in seen:
                prior = seen[template.name]
                message = (
                    f"提示词模板 {template.name} 在{prior.source_label}目录与"
                    f"{template.source_label}目录均存在；按项目优先使用 {prior.path}，"
                    f"已忽略 {template.path}"
                )
                logger.warning(message)
                result.warnings.append(message)
                continue
            if template.name in reserved:
                template = replace(template, conflicts_with_builtin=True)
                message = (
                    f"提示词模板 {template.name} 与内置命令 /{template.name} 撞名，"
                    f"内置命令优先，该模板不会生效（{template.path}）"
                )
                logger.warning(message)
                result.warnings.append(message)
            seen[template.name] = template
            result.templates.append(template)
    return result


def _load_prompt(path: Path, source: str, warnings: list[str]) -> PromptTemplate | None:
    """加载单个模板文件；失败返回 ``None`` 并记录 warning。"""
    name = path.stem.strip().lower()
    if not _valid_name(name):
        message = (
            f"模板文件名不可用作命令，已跳过：{path}"
            f"（name={name!r}，只允许字母数字与 . - _）"
        )
        logger.warning(message)
        warnings.append(message)
        return None
    try:
        text = _read_text(path)
    except OSError as exc:
        message = f"读取模板失败：{path}（{exc}）"
        logger.warning(message)
        warnings.append(message)
        return None
    except Exception as exc:  # noqa: BLE001 - 编码异常等
        message = f"模板解析异常，已跳过：{path}（{exc}）"
        logger.warning(message)
        warnings.append(message)
        return None

    fields: dict[str, str] = {}
    body = text
    try:
        parsed_fields, parsed_body = parse_frontmatter(text)
        if parsed_fields and set(parsed_fields).issubset(_PROMPT_FRONTMATTER_KEYS):
            fields, body = parsed_fields, parsed_body
        # 否则按“正文里的 --- 分隔线”处理：保留原文，不吞正文。
    except FrontmatterError:
        logger.debug("模板 %s 的 --- 块不按 frontmatter 处理，保留正文", path)
    except Exception as exc:  # noqa: BLE001 - 解析异常只影响描述
        logger.debug("模板 %s frontmatter 解析异常（已忽略）：%s", path, exc)

    body = _normalize(body).strip()
    if not body:
        message = f"模板正文为空，已跳过：{path}"
        logger.warning(message)
        warnings.append(message)
        return None

    description = str(fields.get("description") or "").strip()
    if not description:
        description = _first_line_description(body)

    return PromptTemplate(
        name=name,
        description=description,
        body=body,
        path=path,
        source=source,
    )


def _first_line_description(body: str) -> str:
    """取正文首个非空行当描述（去掉 Markdown 标题前缀并截断）。"""
    for raw in body.split("\n"):
        line = raw.strip().lstrip("#").strip()
        if line:
            return line[:_MAX_TEMPLATE_DESCRIPTION]
    return ""


def find_prompt(name: str, scan: PromptScan | None = None) -> PromptTemplate | None:
    """按名查找模板（大小写不敏感），省略 scan 时重新扫描。"""
    return (scan or scan_prompts()).find(name)


ARGUMENTS_PLACEHOLDER = "$ARGUMENTS"


def render_prompt(template: PromptTemplate, arguments: str = "") -> str:
    """把模板正文渲染成本轮用户输入。

    规则：正文含 ``$ARGUMENTS`` 时替换为参数（多处全部替换）；不含时把非空参数
    追加到正文末尾。参数为空时不追加任何内容。
    """
    body = template.body
    args = str(arguments or "").strip()
    if ARGUMENTS_PLACEHOLDER in body:
        return body.replace(ARGUMENTS_PLACEHOLDER, args).strip()
    if args:
        return f"{body}\n\n{args}".strip()
    return body.strip()


# ---------------------------------------------------------------------------
# 一次性技能注入（/skill:<name>）
# ---------------------------------------------------------------------------
_STAGED: dict[str, Any] = {"skill": None, "used": False}


def stage_skill(skill: Skill) -> None:
    """记住下一个可用轮次要注入的技能（一次性）。"""
    _STAGED["skill"] = skill
    _STAGED["used"] = False


def pending_skill_name() -> str | None:
    """当前待注入（尚未被使用）的技能名；没有时返回 ``None``。"""
    skill = _STAGED.get("skill")
    return skill.name if isinstance(skill, Skill) else None


def clear_staged_skill() -> None:
    """清空一次性技能状态（``/clear``、切换技能、退出时用）。"""
    _STAGED["skill"] = None
    _STAGED["used"] = False


def _take_staged_skill() -> Skill | None:
    """取出待注入技能并标记为“本轮已用”（下一行输入时才真正清空）。

    同一轮里模型可能多次调用（工具循环），只有第一次返回技能正文；之后
    只返回 ``None``，避免同一份正文被重复拼进每次重建的系统提示。
    """
    skill = _STAGED.get("skill")
    if not isinstance(skill, Skill) or _STAGED.get("used"):
        return None
    _STAGED["used"] = True
    return skill


def begin_input_line() -> None:
    """开始一行新输入：上一轮已用过的一次性技能到此清空。

    由 :func:`cli.commands.parse_command` 在每行输入最前面调用——REPL 每读一行
    都会先解析命令，因此这里就是“上一轮结束、下一轮开始”的可靠时机。
    同一轮里模型多次调用（工具循环）不受影响：那期间不会读入新行。
    """
    skill = _STAGED.get("skill")
    if isinstance(skill, Skill) and _STAGED.get("used"):
        logger.debug("一次性技能已用完，清空：%s", skill.name)
        _STAGED["skill"] = None
        _STAGED["used"] = False


def prompt_additions() -> str:
    """系统提示附加段：``[可用技能]`` + 本轮一次性技能正文。

    返回：需要拼到系统提示末尾的文本；没有任何技能时返回空串。
    异常一律吞掉并记 WARNING——技能是增强项，不能影响对话。
    """
    blocks: list[str] = []
    try:
        scan = scan_skills()
    except Exception as exc:  # noqa: BLE001 - 扫描异常不影响本轮对话
        logger.warning("扫描技能目录失败（本轮不注入技能提示）：%s", exc)
        scan = None
    if scan is not None and scan.skills:
        lines = ["[可用技能]"]
        lines.extend(skill.prompt_line() for skill in scan.skills[:_MAX_SKILLS_IN_PROMPT])
        hidden = len(scan.skills) - _MAX_SKILLS_IN_PROMPT
        if hidden > 0:
            lines.append(f"- 另有 {hidden} 个技能未列出，用户可用 /skills 查看。")
        lines.append(
            "需要某个技能的详细步骤时，调用 load_skill 工具（name=<技能名>）获取正文；"
            "用户也可以 /skill:<名称> 手动加载（一次性生效）。"
        )
        # 技能幻觉护栏：只允许使用本段列出的技能，避免模型在回复里补造能力。
        lines.append(
            "只列上面出现的技能；不要补充、猜测或编造任何未列出的技能名或能力。"
            "没有匹配的技能时，直接说没有合适的技能，并按普通工具完成任务。"
        )
        blocks.append("\n".join(lines))

    try:
        staged = _take_staged_skill()
    except Exception as exc:  # noqa: BLE001 - 状态异常不影响其他段
        logger.warning("读取待注入技能失败：%s", exc)
        staged = None
    if staged is not None:
        blocks.append(f"[已加载技能 {staged.name}]\n{staged.body}")
        logger.info("已把技能 %s 注入本轮系统提示（一次性）", staged.name)
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# 系统提示注入点（不改动 agent/graph.py 源码）
# ---------------------------------------------------------------------------
_HOOK_MARK = "__skills_prompt_hook__"


def install_system_prompt_hook() -> bool:
    """把 :func:`prompt_additions` 挂到内核系统提示末尾。

    内核本阶段没有系统提示扩展点，且本任务不改 ``agent/graph.py``，因此在运行期
    包装 ``graph._build_system_prompt``（幂等；``agent.graph`` 不可用时返回 False）。
    返回：本次是否真的装上了钩子。
    """
    try:
        from . import graph
    except Exception as exc:  # noqa: BLE001 - 内核不可用时不安装，不影响命令
        logger.debug("agent.graph 不可用，跳过技能提示注入：%s", exc)
        return False

    original = getattr(graph, "_build_system_prompt", None)
    if original is None or getattr(original, _HOOK_MARK, False):
        return False

    def _build_system_prompt_with_skills(*args: Any, **kwargs: Any) -> str:
        """先走内核原有组装，再追加技能提示段。"""
        base = original(*args, **kwargs)
        try:
            extra = prompt_additions()
        except Exception as exc:  # noqa: BLE001 - 技能提示失败不影响系统提示
            logger.warning("生成技能提示失败（本轮跳过）：%s", exc)
            return base
        return f"{base}\n\n{extra}" if extra else base

    setattr(_build_system_prompt_with_skills, _HOOK_MARK, True)
    setattr(_build_system_prompt_with_skills, "__wrapped__", original)
    graph._build_system_prompt = _build_system_prompt_with_skills  # type: ignore[attr-defined]
    logger.debug("已在系统提示末尾挂载技能注入点")
    return True


def uninstall_system_prompt_hook() -> bool:
    """撤销 :func:`install_system_prompt_hook`（单测/热重载用）。"""
    from . import graph

    current = getattr(graph, "_build_system_prompt", None)
    original = getattr(current, "__wrapped__", None)
    if current is None or not getattr(current, _HOOK_MARK, False) or original is None:
        return False
    graph._build_system_prompt = original  # type: ignore[attr-defined]
    return True


def system_prompt_hook_installed() -> bool:
    """当前进程是否已把技能提示钩子挂到内核系统提示上。

    与 :func:`install_system_prompt_hook` 不同，本函数只读不安装，供 daemon
    启动日志与自检报告使用。
    """
    try:
        from . import graph
    except Exception:  # noqa: BLE001 - 内核不可用时按未安装处理
        return False
    current = getattr(graph, "_build_system_prompt", None)
    return bool(current is not None and getattr(current, _HOOK_MARK, False))


def skill_command_entries(scan: SkillScan | None = None) -> list[tuple[str, str, str]]:
    """``/skill:<name>`` 形式的命令候选（供 ``cli.completion.register_commands``）。"""
    scan = scan or scan_skills()
    return [
        (
            f"skill:{skill.name}",
            skill.description or f"加载技能 {skill.name} 的完整指令（一次性）",
            "skill",
        )
        for skill in scan.skills
    ]


def prompt_command_entries(scan: PromptScan | None = None) -> list[tuple[str, str, str]]:
    """模板对应的命令候选（``/文件名``）。"""
    scan = scan or scan_prompts()
    return [
        (template.name, template.description or f"执行提示词模板 {template.name}", "prompt")
        for template in scan.templates
    ]


# 导入即安装：CLI 启动（``cli.commands`` 导入本模块）后第一轮对话就能看到技能列表。
install_system_prompt_hook()