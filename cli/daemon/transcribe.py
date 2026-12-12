"""OpenAI-compatible speech-to-text for the daemon (P4-5).

The transcription upstream is deliberately separate from the chat gateway:
``TRANSCRIBE_BASE_URL`` must point at an OpenAI-compatible server exposing
``/v1/audio/transcriptions``. When it is empty the API returns 503 with an
explicit setup hint instead of pretending the feature works. The client is
built with the same local-proxy bypass as :mod:`agent.llm`.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

from openai import OpenAI

from agent import config, provider

logger = logging.getLogger(__name__)

# httpx 是 openai 的传递依赖，与 agent/llm.py 保持同样的动态导入方式。
_httpx = importlib.import_module("httpx")

NOT_CONFIGURED_MESSAGE = (
    "语音转写未配置：请设置 TRANSCRIBE_BASE_URL"
    "（OpenAI 兼容 /v1/audio/transcriptions）"
)

ALLOWED_CONTENT_TYPES = frozenset(
    {
        "audio/webm",
        "audio/ogg",
        "audio/wav",
        "audio/x-wav",
        "audio/mpeg",
        "audio/mp4",
        "video/webm",
    }
)

_EXTENSIONS: dict[str, str] = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
}


class TranscribeError(RuntimeError):
    """A user-facing transcription failure with an HTTP status code."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)


def is_configured() -> bool:
    """True when ``TRANSCRIBE_BASE_URL`` is non-empty (configuration exists)."""
    try:
        return bool(config.get_settings().transcribe_base_url.strip())
    except Exception:  # noqa: BLE001 - a broken config is "not configured"
        return False


def _media_type(content_type: str) -> str:
    """Strip multipart parameters such as ``;codecs=opus`` and lower-case."""
    return str(content_type or "").split(";", 1)[0].strip().lower()


def _filename_for(media_type: str) -> str:
    return f"recording.{_EXTENSIONS.get(media_type, 'bin')}"


def _build_client(settings: config.Settings) -> Any:
    base_url = settings.transcribe_base_url.strip().rstrip("/")
    kwargs: dict[str, Any] = {
        "api_key": settings.transcribe_api_key.strip() or "not-needed",
        "base_url": base_url,
        "timeout": settings.transcribe_timeout,
        # Transcription requests are short user actions; do not silently
        # multiply an upstream failure into several retries.
        "max_retries": 0,
    }
    try:
        is_local = provider.is_local_base_url(base_url)
    except Exception:  # noqa: BLE001 - URL classification is best-effort
        is_local = False
    if is_local:
        kwargs["http_client"] = _httpx.Client(trust_env=False)
    return OpenAI(**kwargs)


def _response_text(response: Any) -> str:
    if isinstance(response, str):
        return response.strip()
    if isinstance(response, dict):
        value = response.get("text")
    else:
        value = getattr(response, "text", None)
    return value.strip() if isinstance(value, str) else ""


def transcribe_audio(
    data: bytes,
    filename: str,
    content_type: str,
    language: str | None = None,
) -> str:
    """Transcribe audio bytes through the configured OpenAI-compatible upstream.

    Raises :class:`TranscribeError` with 503 (not configured), 400 (empty or
    unsupported content type), 413 (too large), 422 (empty text) or 502
    (upstream failure). Never returns an empty string.
    """
    settings = config.get_settings()
    if not settings.transcribe_base_url.strip():
        raise TranscribeError(503, NOT_CONFIGURED_MESSAGE)
    if not data:
        raise TranscribeError(400, "音频内容为空")

    media_type = _media_type(content_type)
    if media_type not in ALLOWED_CONTENT_TYPES:
        allowed = "、".join(sorted(ALLOWED_CONTENT_TYPES))
        raise TranscribeError(
            400,
            f"不支持的音频格式：{content_type or '未提供'}（允许：{allowed}）",
        )
    if len(data) > settings.transcribe_max_bytes:
        raise TranscribeError(
            413,
            f"音频超过大小上限（{len(data)} > {settings.transcribe_max_bytes} 字节）",
        )

    model = settings.transcribe_model or config.DEFAULT_TRANSCRIBE_MODEL
    kwargs: dict[str, Any] = {
        "model": model,
        # The OpenAI SDK accepts (filename, bytes, content_type).
        "file": (filename or _filename_for(media_type), data, media_type),
    }
    if language:
        language = str(language).strip()
        if language:
            kwargs["language"] = language

    client = None
    try:
        client = _build_client(settings)
        response = client.audio.transcriptions.create(**kwargs)
    except Exception as exc:  # noqa: BLE001 - upstream is converted to 502
        logger.warning("语音转写上游失败：%s", exc)
        detail = str(exc).strip() or exc.__class__.__name__
        raise TranscribeError(502, f"语音转写上游失败：{detail[:400]}") from exc
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing must not mask a result
                pass

    text = _response_text(response)
    if not text:
        raise TranscribeError(422, "没有识别到语音内容")
    return text