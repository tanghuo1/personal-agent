"""提示词模板扫描与渲染（由 :mod:`agent.skills` 集中 re-export）。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from .logging_setup import get_logger
from .skills_scan import (
    FrontmatterError,
    _MAX_TEMPLATE_DESCRIPTION,
    _PROMPT_FRONTMATTER_KEYS,
    _normalize,
    _physical_root,
    _read_text,
    _skills_module,
    _valid_name,
    default_prompt_roots,
    parse_frontmatter,
)

logger = get_logger("agent.skills")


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
    for source, root in list(roots) if roots is not None else _skills_module().default_prompt_roots():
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
    return (scan or _skills_module().scan_prompts()).find(name)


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
