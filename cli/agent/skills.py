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

from __future__ import annotations

from . import config  # noqa: F401
from .logging_setup import get_logger
from .skills_scan import *  # noqa: F401,F403
from .skills_scan import (  # noqa: F401
    _FRONTMATTER_KEY,
    _NAME_PATTERN,
    _NAME_SEGMENT_PATTERN,
    _MAX_DESCRIPTION_IN_PROMPT,
    _MAX_SKILLS_IN_PROMPT,
    _MAX_TEMPLATE_DESCRIPTION,
    _PROMPT_FRONTMATTER_KEYS,
    _load_skill,
    _normalize,
    _physical_root,
    _read_source_metadata,
    _read_text,
    _skills_module,
    _unquote,
    _valid_name,
)
from .skills_prompts import *  # noqa: F401,F403
from .skills_prompts import _first_line_description, _load_prompt  # noqa: F401
from .skills_staging import *  # noqa: F401,F403
from .skills_staging import _HOOK_MARK, _STAGED, _take_staged_skill  # noqa: F401
from .skills_install_source import *  # noqa: F401,F403
from .skills_install_source import (  # noqa: F401
    _PENDING_INSTALLS,
    _PENDING_LOCK,
    _allowed_skill_file,
    _build_skill_diff,
    _collect_github_skill_files,
    _collect_local_skill_files,
    _download_github_zip,
    _files_sha256,
    _install_outbound_proxy,
    _make_install_transport,
    _parse_github_source,
    _parse_installed_skill,
    _pop_pending_install,
    _raise_rejected_files,
    _read_existing_skill_files,
    _resolve_install_host,
    _store_pending_install,
    _validate_install_relpath,
    _validate_install_target,
)
from .skills_install_flow import *  # noqa: F401,F403
from .skills_install_flow import (  # noqa: F401
    confirm_install,
    preview_skill_install,
    remove_skill,
)

logger = get_logger("agent.skills")

__all__ = [
    "ALLOWED_SKILL_EXTENSIONS",
    "MAX_SKILL_INSTALL_BYTES",
    "SOURCE_METADATA_FILENAME",
    "THIRD_PARTY_NOTICE",
    "FrontmatterError",
    "PromptScan",
    "PromptTemplate",
    "Skill",
    "SkillInstallError",
    "SkillInstallPlan",
    "SkillScan",
    "SkillSource",
    "begin_input_line",
    "cancel_skill_install",
    "clear_staged_skill",
    "confirm_skill_install",
    "default_prompt_roots",
    "default_skill_roots",
    "find_prompt",
    "find_skill",
    "format_skill_install_preview",
    "get_skill",
    "install_system_prompt_hook",
    "parse_frontmatter",
    "parse_skill_source",
    "pending_skill_name",
    "prepare_skill_install",
    "project_prompts_dir",
    "project_skills_dir",
    "prompt_additions",
    "prompt_command_entries",
    "remove_installed_skill",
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

install_system_prompt_hook()
