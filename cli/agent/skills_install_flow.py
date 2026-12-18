"""技能安装预览/确认/移除流程（由 :mod:`agent.skills` 集中 re-export）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .logging_setup import get_logger
from .skills_scan import (
    SKILL_FILENAME,
    SOURCE_METADATA_FILENAME,
    Skill,
    _physical_root,
    _valid_name,
    project_skills_dir,
    user_skills_dir,
)
from .skills_staging import _STAGED, clear_staged_skill, pending_skill_name
from .skills_install_source import (
    SkillInstallError,
    SkillInstallPlan,
    SkillSource,
    _build_skill_diff,
    _collect_github_skill_files,
    _collect_local_skill_files,
    _files_sha256,
    _parse_installed_skill,
    _parse_github_source,
    _pop_pending_install,
    _read_existing_skill_files,
    _store_pending_install,
    _validate_install_relpath,
    parse_skill_source,
)

logger = get_logger("agent.skills")


def prepare_skill_install(source: str | Path) -> SkillInstallPlan:
    """读取并校验来源，生成安装预览（只读，不写任何技能文件）。"""
    spec = parse_skill_source(source)
    archive_sha256 = ""
    if spec.kind == "local":
        files = _collect_local_skill_files(spec)
        fallback_name = spec.path.name if spec.path is not None else "skill"
    else:
        files, archive_sha256 = _collect_github_skill_files(spec)
        fallback_name = Path(spec.subpath).name if spec.subpath else spec.repo
    name, description, skill_md, body = _parse_installed_skill(files, fallback_name)
    target = user_skills_dir() / name
    if spec.kind == "local" and spec.path is not None:
        if _physical_root(spec.path) == _physical_root(target):
            raise SkillInstallError(
                "源文件夹与安装目标相同，无法覆盖自身。", code="same_path"
            )
    overwrite = False
    try:
        overwrite = target.exists()
    except OSError:
        overwrite = False
    diff = _build_skill_diff(_read_existing_skill_files(target), files) if overwrite else ""
    plan = SkillInstallPlan(
        token=uuid.uuid4().hex,
        name=name,
        description=description,
        skill_md=skill_md,
        body=body,
        files=files,
        source=spec,
        sha256=_files_sha256(files),
        total_size=sum(len(content) for content in files.values()),
        overwrite=overwrite,
        existing_path=target if overwrite else None,
        diff=diff,
        archive_sha256=archive_sha256,
        created_at=time.time(),
    )
    _store_pending_install(plan)
    return plan


def format_skill_install_preview(plan: SkillInstallPlan) -> str:
    """把安装预览格式化为终端可读文本（含全部文件列表、大小与 SKILL.md 全文）。"""
    source_line = plan.source.raw
    if plan.source.kind == "github":
        source_line += f"（codeload ref: {plan.source.ref or 'HEAD'}）"
    lines = [
        "技能安装预览（尚未写入任何文件）",
        f"技能名：{plan.name}",
        f"描述：{plan.description or '（无描述）'}",
        f"来源：{source_line}",
        f"文件（{len(plan.files)} 个，共 {plan.total_size} 字节）：",
    ]
    for item in plan.file_list():
        lines.append(f"  - {item['path']}（{item['size']} 字节）")
    lines.append("SKILL.md 全文：")
    lines.append("----- SKILL.md -----")
    lines.append(plan.skill_md.rstrip("\n"))
    lines.append("----- 结束 -----")
    if plan.overwrite:
        lines.append(f"同名技能已存在：{plan.existing_path}")
        lines.append("覆盖差异（diff）：")
        lines.append(plan.diff)
        lines.append("确认后将覆盖现有同名技能。")
    return "\n".join(lines)


def confirm_skill_install(token: str) -> dict[str, Any]:
    """用户确认后把预览计划原子写入 ``user_skills_dir()/<name>/``。"""
    plan = _pop_pending_install(token)
    base = user_skills_dir()
    try:
        base.mkdir(parents=True, exist_ok=True)
        base_resolved = base.resolve()
    except (OSError, RuntimeError) as exc:
        raise SkillInstallError(f"无法创建用户技能目录：{exc}", code="io_error") from None
    target = (base_resolved / plan.name).resolve()
    if target.parent != base_resolved:
        raise SkillInstallError("技能名越出用户技能目录，已拒绝。", code="invalid_name")
    if (
        plan.source.kind == "local"
        and plan.source.path is not None
        and _physical_root(plan.source.path) == target
    ):
        raise SkillInstallError(
            "源文件夹与安装目标相同，无法覆盖自身。", code="same_path"
        )
    stage: Path | None = None
    backup: Path | None = None
    try:
        stage = Path(
            tempfile.mkdtemp(prefix=f".install-{plan.name}-", dir=str(base_resolved))
        )
        stage_resolved = stage.resolve()
        for rel, content in sorted(plan.files.items()):
            _validate_install_relpath(rel)
            destination = (stage_resolved / rel).resolve()
            if not destination.is_relative_to(stage_resolved):
                raise SkillInstallError(f"拒绝越界路径：{rel}", code="zip_slip")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        installed_at = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        metadata: dict[str, Any] = {
            "name": plan.name,
            "source": plan.source.raw,
            "kind": plan.source.kind,
            "url": plan.source.codeload_url or plan.source.raw,
            "ref": plan.source.ref
            or ("HEAD" if plan.source.kind == "github" else ""),
            "commit": plan.commit,
            "sha256": plan.sha256,
            "installed_at": installed_at,
            "files": plan.file_list(),
        }
        if plan.archive_sha256:
            metadata["archive_sha256"] = plan.archive_sha256
        (stage_resolved / SOURCE_METADATA_FILENAME).write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if target.exists():
            backup = base_resolved / f".backup-{plan.name}-{uuid.uuid4().hex[:8]}"
            os.replace(target, backup)
        try:
            os.replace(stage, target)
        except Exception:
            if backup is not None and backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        if backup is not None:
            if backup.is_dir() and not backup.is_symlink():
                shutil.rmtree(backup, ignore_errors=True)
            else:
                try:
                    backup.unlink()
                except OSError:
                    pass
    except SkillInstallError:
        raise
    except OSError as exc:
        raise SkillInstallError(f"安装技能失败：{exc}", code="io_error") from None
    finally:
        if stage is not None and stage.exists():
            shutil.rmtree(stage, ignore_errors=True)

    staged = _STAGED.get("skill")
    if isinstance(staged, Skill) and staged.name == plan.name:
        clear_staged_skill()
    logger.info("已安装技能 %s（来源：%s）", plan.name, plan.source.raw)
    return {
        "ok": True,
        "name": plan.name,
        "path": str(target),
        "overwritten": plan.overwrite,
        "sha256": plan.sha256,
        "source": metadata,
    }


def remove_installed_skill(name: str) -> dict[str, Any]:
    """移除用户目录下已安装的技能（项目技能与路径穿越一律拒绝）。"""
    target_name = str(name or "").strip().lower()
    if not _valid_name(target_name):
        raise SkillInstallError(
            f"技能名不合法：{name!r}（只允许字母数字与 . - _）", code="invalid_name"
        )
    base_resolved = _physical_root(user_skills_dir())
    target_raw = user_skills_dir() / target_name
    target = _physical_root(target_raw)
    if target.parent != base_resolved or target == base_resolved:
        raise SkillInstallError("技能名越出用户技能目录，已拒绝。", code="invalid_name")
    if target_raw.is_symlink():
        raise SkillInstallError("拒绝移除符号链接形式的技能目录。", code="invalid_name")
    if not target.is_dir():
        project_skill = project_skills_dir() / target_name
        if project_skill.is_dir():
            raise SkillInstallError(
                f"技能 {target_name} 位于项目目录，不能通过 /skill remove 删除。",
                code="project_skill",
            )
        raise SkillInstallError(
            f"技能不存在：用户目录未找到已安装技能 {target_name}", code="not_found"
        )
    try:
        shutil.rmtree(target)
    except OSError as exc:
        raise SkillInstallError(f"移除技能失败：{exc}", code="io_error") from None
    if pending_skill_name() == target_name:
        clear_staged_skill()
    logger.info("已移除已安装技能 %s（%s）", target_name, target)
    return {"ok": True, "removed": target_name, "path": str(target)}


# 便捷别名（供内部/测试调用）。
preview_skill_install = prepare_skill_install
confirm_install = confirm_skill_install
remove_skill = remove_installed_skill


def cancel_skill_install(token: str) -> None:
    """丢弃一次未确认的安装预览（用户拒绝时调用；无效 token 静默忽略）。"""
    try:
        _pop_pending_install(token)
    except SkillInstallError:
        pass
