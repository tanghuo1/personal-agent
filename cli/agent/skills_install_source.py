"""技能安装来源解析与下载（由 :mod:`agent.skills` 集中 re-export）。"""

import difflib
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import quote, unquote, urlsplit

from . import config
from .logging_setup import get_logger

logger = get_logger("agent.skills")

from .skills_scan import (
    ALLOWED_SKILL_EXTENSIONS,
    CODELOAD_HOST,
    GITHUB_HOST,
    MAX_SKILL_FILES,
    MAX_SKILL_INSTALL_BYTES,
    MAX_SKILL_ZIP_BYTES,
    SKILL_FILENAME,
    SKILL_INSTALL_CONFIRM_TTL,
    SOURCE_METADATA_FILENAME,
    FrontmatterError,
    _NAME_SEGMENT_PATTERN,
    _normalize,
    _valid_name,
    parse_frontmatter,
)

# ---------------------------------------------------------------------------
# F4：技能安装（本地文件夹与 GitHub zip）
# ---------------------------------------------------------------------------
class SkillInstallError(ValueError):
    """技能安装被拒绝：携带可读说明、被拒绝文件清单与机器可读错误码。"""

    def __init__(
        self,
        message: str,
        *,
        rejected: Sequence[str] | None = None,
        code: str = "invalid",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.rejected = list(rejected or [])
        self.code = code


@dataclass(frozen=True)
class SkillSource:
    """解析后的安装来源。"""

    kind: str  # local | github
    raw: str
    path: Path | None = None
    owner: str = ""
    repo: str = ""
    ref: str = ""
    subpath: str = ""
    codeload_url: str = ""


@dataclass
class SkillInstallPlan:
    """安装预览：确认前不写磁盘，确认时按此计划原子落盘。"""

    token: str
    name: str
    description: str
    skill_md: str
    body: str
    files: dict[str, bytes]
    source: SkillSource
    sha256: str
    total_size: int
    overwrite: bool
    existing_path: Path | None
    diff: str
    archive_sha256: str = ""
    created_at: float = 0.0
    # R1 能力标签：技能安装会长期影响行为，标 persist；无论权限模式都必须用户确认。
    capabilities: frozenset[str] = frozenset({"persist"})
    third_party: bool = True

    def file_list(self) -> list[dict[str, Any]]:
        """全部文件与大小（按路径排序）。"""
        return [
            {"path": rel, "size": len(self.files[rel])}
            for rel in sorted(self.files, key=str.lower)
        ]

    @property
    def commit(self) -> str:
        """已知 commit（仅当 ref 本身是 40 位 sha 时）。"""
        if re.fullmatch(r"[0-9a-fA-F]{40}", self.source.ref or ""):
            return self.source.ref
        return ""

    def as_dict(self) -> dict[str, Any]:
        """给桌面端/API 的预览载荷（尚未落盘）。"""
        return {
            "token": self.token,
            "name": self.name,
            "description": self.description,
            "source": self.source.raw,
            "sourceKind": self.source.kind,
            "ref": self.source.ref or ("HEAD" if self.source.kind == "github" else ""),
            "sha256": self.sha256,
            "totalSize": self.total_size,
            "files": self.file_list(),
            "skillMd": self.skill_md,
            "overwrite": self.overwrite,
            "diff": self.diff,
            "existingPath": str(self.existing_path) if self.existing_path else "",
            "confirmationRequired": True,
            "capabilities": sorted(self.capabilities),
            "thirdParty": self.third_party,
        }


_PENDING_INSTALLS: dict[str, tuple[SkillInstallPlan, float]] = {}
_PENDING_LOCK = threading.RLock()


def _store_pending_install(plan: SkillInstallPlan) -> None:
    now = time.time()
    with _PENDING_LOCK:
        for key, (_, expires_at) in list(_PENDING_INSTALLS.items()):
            if expires_at <= now:
                _PENDING_INSTALLS.pop(key, None)
        _PENDING_INSTALLS[plan.token] = (plan, now + SKILL_INSTALL_CONFIRM_TTL)


def _pop_pending_install(token: str) -> SkillInstallPlan:
    key = str(token or "").strip()
    with _PENDING_LOCK:
        entry = _PENDING_INSTALLS.pop(key, None)
    if entry is None or entry[1] <= time.time():
        raise SkillInstallError(
            "确认 token 无效或已失效，请重新执行 /skill install <来源> 查看预览。",
            code="invalid_token",
        )
    return entry[0]


def _parse_github_source(raw: str) -> SkillSource:
    if raw.lower().startswith("git@"):
        raise SkillInstallError(
            "仅支持 https://github.com/<owner>/<repo>[/tree/<ref>/<path>] 链接"
            "（不支持 git clone / ssh）",
            code="invalid_source",
        )
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise SkillInstallError(f"GitHub 链接解析失败：{exc}", code="invalid_source") from None
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != GITHUB_HOST:
        raise SkillInstallError(
            "仅支持本地文件夹或 https://github.com/<owner>/<repo>[/tree/<ref>/<path>] 链接",
            code="invalid_source",
        )
    try:
        has_port = parsed.port is not None
    except ValueError:
        has_port = True
    if (
        "@" in parsed.netloc
        or has_port
        or parsed.query
        or parsed.fragment
    ):
        raise SkillInstallError(
            "不支持的 GitHub 链接格式（不允许凭据、端口、查询参数或锚点）",
            code="invalid_source",
        )
    segments = [unquote(item) for item in parsed.path.split("/") if item]
    if len(segments) < 2:
        raise SkillInstallError(
            "GitHub 链接格式应为 https://github.com/<owner>/<repo>[/tree/<ref>/<path>]",
            code="invalid_source",
        )
    owner, repo = segments[0], segments[1]
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    for label, value in (("owner", owner), ("repo", repo)):
        if value in (".", "..") or not _NAME_SEGMENT_PATTERN.match(value):
            raise SkillInstallError(f"GitHub 链接中的 {label} 不合法：{value!r}", code="invalid_source")

    ref = ""
    subpath = ""
    if len(segments) == 2:
        pass
    elif len(segments) >= 4 and segments[2] == "tree":
        ref = segments[3]
        if not ref or ref in (".", "..") or any(ch in ref for ch in ("/", "\\", ":")):
            raise SkillInstallError(f"GitHub ref 不合法：{ref!r}", code="invalid_source")
        sub_parts = segments[4:]
        for part in sub_parts:
            if not part or part in (".", "..") or "\\" in part or ":" in part:
                raise SkillInstallError(f"GitHub 路径不合法：{part!r}", code="invalid_source")
        subpath = "/".join(sub_parts)
    else:
        raise SkillInstallError(
            "GitHub 链接格式应为 https://github.com/<owner>/<repo>[/tree/<ref>/<path>]",
            code="invalid_source",
        )

    target_ref = ref or "HEAD"
    codeload = (
        f"https://{CODELOAD_HOST}/{owner}/{repo}/zip/{quote(target_ref, safe='')}"
    )
    return SkillSource(
        kind="github",
        raw=raw,
        owner=owner,
        repo=repo,
        ref=ref,
        subpath=subpath,
        codeload_url=codeload,
    )


def parse_skill_source(value: str | Path) -> SkillSource:
    """解析安装来源：本地文件夹路径或 GitHub 仓库/子目录链接。"""
    raw = str(value or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        raw = raw[1:-1].strip()
    if not raw:
        raise SkillInstallError(
            "缺少安装来源：请提供本地技能文件夹路径或 https://github.com/<owner>/<repo> 链接",
            code="invalid_source",
        )
    lowered = raw.lower()
    if (
        lowered.startswith(("http://", "https://"))
        or "github.com/" in lowered
        or lowered.startswith("git@")
    ):
        return _parse_github_source(raw)
    path = Path(raw).expanduser()
    try:
        is_dir = path.is_dir()
    except OSError:
        is_dir = False
    if not is_dir:
        raise SkillInstallError(f"本地技能文件夹不存在或不是目录：{raw}", code="invalid_source")
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = path.absolute()
    return SkillSource(kind="local", raw=raw, path=resolved)


def _validate_install_relpath(name: str) -> str:
    """校验安装包内的相对路径：拒绝绝对路径、盘符、反斜杠与 ``..``（zip slip）。"""
    raw = str(name or "")
    if not raw or "\x00" in raw:
        raise SkillInstallError(f"拒绝不安全的文件路径：{raw!r}", code="zip_slip")
    if raw.startswith("/") or raw.startswith("\\") or re.match(r"^[A-Za-z]:", raw):
        raise SkillInstallError(f"拒绝绝对路径或盘符路径：{raw}（zip slip）", code="zip_slip")
    if "\\" in raw:
        raise SkillInstallError(f"拒绝含反斜杠的路径：{raw}（zip slip）", code="zip_slip")
    for part in raw.split("/"):
        if part in ("", ".", ".."):
            raise SkillInstallError(
                f"拒绝包含 .. 或空段的路径：{raw}（zip slip）", code="zip_slip"
            )
    return raw


def _allowed_skill_file(rel: str) -> bool:
    return Path(rel).suffix.lower() in ALLOWED_SKILL_EXTENSIONS


def _raise_rejected_files(rejected: Sequence[str]) -> None:
    items = list(rejected)
    allowed = " / ".join(sorted(ALLOWED_SKILL_EXTENSIONS))
    listing = "\n".join(f"  - {item}" for item in items[:50])
    more = f"\n  … 其余 {len(items) - 50} 个未列出" if len(items) > 50 else ""
    raise SkillInstallError(
        f"包含不允许的文件（只接受 {allowed} 文件），已拒绝并列出 {len(items)} 个：\n"
        f"{listing}{more}",
        rejected=items,
        code="disallowed_files",
    )


def _collect_local_skill_files(source: SkillSource) -> dict[str, bytes]:
    """递归收集本地技能文件夹并应用白名单/大小限制。"""
    root = source.path
    if root is None:
        raise SkillInstallError("本地技能文件夹不存在。", code="invalid_source")
    files: dict[str, bytes] = {}
    rejected: list[str] = []
    total = 0
    try:
        walker = os.walk(root, followlinks=False)
        for dirpath, dirnames, filenames in walker:
            base = Path(dirpath)
            kept: list[str] = []
            for dirname in sorted(dirnames, key=str.lower):
                candidate = base / dirname
                if candidate.is_symlink():
                    rejected.append(candidate.relative_to(root).as_posix())
                else:
                    kept.append(dirname)
            dirnames[:] = kept
            for filename in sorted(filenames, key=str.lower):
                path = base / filename
                rel = path.relative_to(root).as_posix()
                if rel == SOURCE_METADATA_FILENAME:
                    # 内部来源元数据由安装器重新生成，不作为技能文件复制。
                    continue
                if path.is_symlink():
                    rejected.append(rel)
                    continue
                if not path.is_file():
                    continue
                _validate_install_relpath(rel)
                if not _allowed_skill_file(rel):
                    rejected.append(rel)
                    continue
                try:
                    size = path.stat().st_size
                except OSError as exc:
                    raise SkillInstallError(f"读取技能文件失败：{rel}（{exc}）") from None
                if size > MAX_SKILL_INSTALL_BYTES or total + size > MAX_SKILL_INSTALL_BYTES:
                    raise SkillInstallError(
                        f"技能总大小超过 1 MB（{MAX_SKILL_INSTALL_BYTES} 字节）上限，已拒绝：{rel}",
                        code="too_large",
                    )
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    raise SkillInstallError(f"读取技能文件失败：{rel}（{exc}）") from None
                if len(data) > MAX_SKILL_INSTALL_BYTES or total + len(data) > MAX_SKILL_INSTALL_BYTES:
                    raise SkillInstallError(
                        f"技能总大小超过 1 MB（{MAX_SKILL_INSTALL_BYTES} 字节）上限，已拒绝",
                        code="too_large",
                    )
                total += len(data)
                files[rel] = data
                if len(files) > MAX_SKILL_FILES:
                    raise SkillInstallError(
                        f"技能文件数超过上限 {MAX_SKILL_FILES}，已拒绝",
                        code="too_many_files",
                    )
    except SkillInstallError:
        raise
    except OSError as exc:
        raise SkillInstallError(f"读取本地技能文件夹失败：{exc}", code="io_error") from None
    if rejected:
        _raise_rejected_files(rejected)
    if SKILL_FILENAME not in files:
        raise SkillInstallError(
            f"技能文件夹缺少 {SKILL_FILENAME}：{source.raw}", code="missing_skill_md"
        )
    return files


def _install_outbound_proxy() -> str:
    try:
        return config.get_outbound_proxy()
    except Exception:  # noqa: BLE001 - 配置不可用时按直连处理
        return ""


def _make_install_transport():
    """安装下载传输层：显式 OUTBOUND_PROXY 时走代理，否则直连（trust_env=False）。"""
    from tools import outbound_policy

    return outbound_policy.make_transport(_install_outbound_proxy() or None)


def _resolve_install_host(host: str, port: int) -> tuple[str, ...]:
    from tools import outbound_policy

    return outbound_policy.resolve_host(host, port)


def _validate_install_target(url: str, *, previous_scheme: str | None = None):
    from tools import outbound_policy

    return outbound_policy.validate_target(
        url, previous_scheme=previous_scheme, resolver=_resolve_install_host
    )


def _download_github_zip(source: SkillSource) -> bytes:
    """只从 codeload.github.com 下载 zip（经 outbound_policy 与 OUTBOUND_PROXY）。"""
    import httpx

    from tools import outbound_policy
    from . import skills as _skills

    if not source.codeload_url:
        raise SkillInstallError("缺少 GitHub 下载地址。", code="invalid_source")
    current_url = source.codeload_url
    previous_scheme: str | None = None
    redirects = 0
    try:
        with httpx.Client(
            transport=_make_install_transport(),
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={
                "User-Agent": outbound_policy.USER_AGENT,
                "Accept": "application/zip",
            },
            follow_redirects=False,
            trust_env=False,
        ) as client:
            while True:
                target = _skills._validate_install_target(
                    current_url, previous_scheme=previous_scheme
                )
                if (target.host or "").lower() != CODELOAD_HOST:
                    raise SkillInstallError(
                        f"拒绝访问非 {CODELOAD_HOST} 的下载地址：{current_url}",
                        code="blocked_host",
                    )
                with client.stream(
                    "GET",
                    outbound_policy.pinned_url(target),
                    headers={"Host": outbound_policy.host_header(target)},
                    extensions={"sni_hostname": target.host},
                ) as response:
                    status = response.status_code
                    if status in outbound_policy.REDIRECT_STATUSES:
                        location = (response.headers.get("location") or "").strip()
                        next_url, redirects = outbound_policy.next_redirect_url(
                            current_url,
                            location,
                            redirects=redirects,
                            status_code=status,
                        )
                        previous_scheme = target.scheme
                        current_url = next_url
                        continue
                    if status < 200 or status >= 300:
                        reason = (response.reason_phrase or "").strip()
                        shown = f"HTTP {status}" + (f" {reason}" if reason else "")
                        raise SkillInstallError(
                            f"下载 GitHub 压缩包失败：{shown}（{current_url}）",
                            code="http_error",
                        )
                    declared = response.headers.get("content-length")
                    if (
                        declared
                        and declared.isdigit()
                        and int(declared) > MAX_SKILL_ZIP_BYTES
                    ):
                        raise SkillInstallError(
                            f"GitHub 压缩包过大（超过 {MAX_SKILL_ZIP_BYTES} 字节上限）",
                            code="too_large",
                        )
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes(64 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_SKILL_ZIP_BYTES:
                            raise SkillInstallError(
                                f"GitHub 压缩包过大（超过 {MAX_SKILL_ZIP_BYTES} 字节上限）",
                                code="too_large",
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
    except SkillInstallError:
        raise
    except outbound_policy.OutboundPolicyError as exc:
        raise SkillInstallError(
            f"GitHub 下载被出站策略拒绝：{exc.message}", code=exc.error_code
        ) from None
    except Exception as exc:  # noqa: BLE001 - 网络/解析异常统一成可读错误
        raise SkillInstallError(f"下载 GitHub 压缩包失败：{exc}", code="network_error") from None


def _collect_github_skill_files(source: SkillSource) -> tuple[dict[str, bytes], str]:
    """下载并安全解压 GitHub zip；返回 (文件表, 归档 sha256)。"""
    data = _download_github_zip(source)
    archive_sha256 = hashlib.sha256(data).hexdigest()
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise SkillInstallError(f"下载内容不是有效的 zip 压缩包：{exc}", code="bad_zip") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_SKILL_FILES * 4:
            raise SkillInstallError("压缩包内条目过多，已拒绝", code="too_many_files")
        entries: list[tuple[str, zipfile.ZipInfo]] = []
        for info in infos:
            name = info.filename
            if info.is_dir():
                stripped = name.rstrip("/")
                if stripped:
                    _validate_install_relpath(stripped)
                continue
            _validate_install_relpath(name)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise SkillInstallError(
                    f"压缩包包含符号链接，已拒绝：{name}", code="symlink"
                )
            if info.flag_bits & 0x1:
                raise SkillInstallError(
                    f"压缩包包含加密条目，已拒绝：{name}", code="encrypted"
                )
            entries.append((name, info))
        if not entries:
            raise SkillInstallError("压缩包为空。", code="bad_zip")
        if len(entries) > MAX_SKILL_FILES:
            raise SkillInstallError(
                f"压缩包文件数超过上限 {MAX_SKILL_FILES}，已拒绝",
                code="too_many_files",
            )

        # GitHub codeload 归档通常带一层 <repo>-<ref>/ 包装；手工压缩包可能没有。
        first_segments = {name.split("/", 1)[0] for name, _ in entries}
        candidates: list[list[tuple[str, zipfile.ZipInfo]]] = []
        if len(first_segments) == 1 and all("/" in name for name, _ in entries):
            prefix = next(iter(first_segments)) + "/"
            candidates.append(
                [(name[len(prefix) :], info) for name, info in entries]
            )
        candidates.append(entries)

        chosen: dict[str, zipfile.ZipInfo] | None = None
        for candidate in candidates:
            sub = source.subpath
            selected: dict[str, zipfile.ZipInfo] = {}
            for name, info in candidate:
                if sub:
                    if not name.startswith(sub + "/"):
                        continue
                    rel = name[len(sub) + 1 :]
                else:
                    rel = name
                selected[rel] = info
            if SKILL_FILENAME in selected:
                chosen = selected
                break
        if chosen is None:
            where = f"路径 {source.subpath!r} 下" if source.subpath else "压缩包根目录"
            raise SkillInstallError(f"{where}缺少 {SKILL_FILENAME}", code="missing_skill_md")

        files: dict[str, bytes] = {}
        rejected: list[str] = []
        total = 0
        for rel in sorted(chosen, key=str.lower):
            info = chosen[rel]
            _validate_install_relpath(rel)
            if rel == SOURCE_METADATA_FILENAME:
                rejected.append(rel)
                continue
            if not _allowed_skill_file(rel):
                rejected.append(rel)
                continue
            if (
                info.file_size > MAX_SKILL_INSTALL_BYTES
                or total + info.file_size > MAX_SKILL_INSTALL_BYTES
            ):
                raise SkillInstallError(
                    f"技能总大小超过 1 MB（{MAX_SKILL_INSTALL_BYTES} 字节）上限，已拒绝：{rel}",
                    code="too_large",
                )
            try:
                with archive.open(info) as stream:
                    allowed_left = MAX_SKILL_INSTALL_BYTES - total
                    content = stream.read(allowed_left + 1)
            except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                raise SkillInstallError(
                    f"读取压缩包条目失败：{rel}（{exc}）", code="bad_zip"
                ) from None
            if len(content) > allowed_left or total + len(content) > MAX_SKILL_INSTALL_BYTES:
                raise SkillInstallError(
                    f"技能总大小超过 1 MB（{MAX_SKILL_INSTALL_BYTES} 字节）上限，已拒绝",
                    code="too_large",
                )
            total += len(content)
            files[rel] = content
            if len(files) > MAX_SKILL_FILES:
                raise SkillInstallError(
                    f"技能文件数超过上限 {MAX_SKILL_FILES}，已拒绝",
                    code="too_many_files",
                )
    if rejected:
        _raise_rejected_files(rejected)
    if SKILL_FILENAME not in files:
        raise SkillInstallError(f"缺少 {SKILL_FILENAME}", code="missing_skill_md")
    return files, archive_sha256


def _parse_installed_skill(files: dict[str, bytes], fallback_name: str) -> tuple[str, str, str, str]:
    """解析待安装 SKILL.md：返回 (name, description, full_text, body)。"""
    raw = files.get(SKILL_FILENAME)
    if raw is None:
        raise SkillInstallError(f"缺少 {SKILL_FILENAME}", code="missing_skill_md")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SkillInstallError(f"{SKILL_FILENAME} 不是合法的 UTF-8 文本。", code="bad_skill_md") from None
    text = _normalize(text)
    try:
        fields, body = parse_frontmatter(text)
    except FrontmatterError as exc:
        raise SkillInstallError(f"{SKILL_FILENAME} frontmatter 解析失败：{exc}", code="bad_skill_md") from None
    name = str(fields.get("name") or fallback_name or "").strip()
    if not _valid_name(name.lower()):
        raise SkillInstallError(
            f"技能名不合法：{name!r}（只允许字母数字与 . - _）", code="bad_name"
        )
    if not body.strip():
        raise SkillInstallError(f"{SKILL_FILENAME} 正文为空，不能安装。", code="bad_skill_md")
    description = str(fields.get("description") or "").strip()
    return name.lower(), description, text, body.strip()


def _files_sha256(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(files[rel]).digest())
    return digest.hexdigest()


def _read_existing_skill_files(target: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    try:
        if not target.is_dir():
            return result
        for path in sorted(target.rglob("*"), key=lambda item: item.as_posix().lower()):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(target).as_posix()
                if rel == SOURCE_METADATA_FILENAME:
                    continue
                result[rel] = path.read_bytes()
            except OSError:
                continue
    except OSError:
        return result
    return result


def _build_skill_diff(old_files: dict[str, bytes], new_files: dict[str, bytes]) -> str:
    lines: list[str] = []
    for rel in sorted(set(old_files) | set(new_files), key=str.lower):
        before = old_files.get(rel)
        after = new_files.get(rel)
        if before == after:
            continue
        if before is None:
            lines.append(f"新增文件：{rel}（{len(after or b'')} 字节）")
        elif after is None:
            lines.append(f"删除文件：{rel}（{len(before)} 字节）")
        else:
            lines.append(f"修改文件：{rel}")
            old_text = before.decode("utf-8", "replace").splitlines()
            new_text = after.decode("utf-8", "replace").splitlines()
            lines.extend(
                difflib.unified_diff(
                    old_text,
                    new_text,
                    fromfile=f"旧/{rel}",
                    tofile=f"新/{rel}",
                    lineterm="",
                )
            )
    if not lines:
        return "（内容无变化：已安装版本与本次待安装版本完全一致）"
    return "\n".join(lines)
