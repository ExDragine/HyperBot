"""Video generation through compatible gateways that still implement the Sora API."""

import asyncio
import base64
import binascii
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urljoin, urlsplit

from openai import DEFAULT_MAX_RETRIES, APIStatusError, AsyncOpenAI, DefaultAsyncHttpxClient
from openai.types.video_create_params import InputReference, VideoCreateParams
from openai.types.video_seconds import VideoSeconds
from openai.types.video_size import VideoSize

from core.infrastructure.configs import current_config, get_provider_profile
from core.infrastructure.http_client import get_http_client
from core.infrastructure.rendering.markdown_media import MAX_BYTES, PublicFetcher, failure_reason
from core.providers.openai import OPENAI_API_HOST, resolve_openai_base_url

logger = logging.getLogger(__name__)

_PENDING_STATUSES = frozenset({"queued", "pending", "in_progress", "processing", "running", "generating"})
_COMPLETED_STATUSES = frozenset({"completed", "succeeded", "success", "done", "ready"})


@dataclass(frozen=True)
class VideoGenerationResult:
    raw: bytes | None = None
    url: str | None = None


@dataclass(frozen=True)
class MediaReference:
    data: bytes
    mime_type: str


def _guess_image_mime_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _guess_video_mime_type(data: bytes) -> str:
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video/x-msvideo"
    return "video/mp4"


def _coerce_media_reference(value: MediaReference | bytes | None, *, default_mime_type: str) -> MediaReference | None:
    if value is None:
        return None
    if isinstance(value, MediaReference):
        return value
    return MediaReference(data=value, mime_type=default_mime_type)


def _file_tuple(reference: MediaReference, *, stem: str) -> tuple[str, bytes, str]:
    extension = {
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
        "video/webm": "webm",
        "video/x-msvideo": "avi",
    }.get(reference.mime_type, "mp4" if reference.mime_type.startswith("video/") else "jpg")
    return f"{stem}.{extension}", reference.data, reference.mime_type


def _job_field(job: object, name: str, default: object = None) -> object:
    """Read a field from SDK models and the envelopes used by video gateways."""
    if isinstance(job, Mapping):
        if name in job and job[name] is not None:
            return job[name]
        for envelope in (job.get("data"), job.get("video"), job.get("result"), job.get("output")):
            if isinstance(envelope, Mapping) and name in envelope:
                return envelope[name]
        return default
    value = getattr(job, name, default)
    if value is not None:
        return value
    for envelope_name in ("data", "video", "result", "output"):
        envelope = getattr(job, envelope_name, None)
        if isinstance(envelope, Mapping) and name in envelope:
            return envelope[name]
        if envelope is not None and hasattr(envelope, name):
            return getattr(envelope, name)
    return default


def _job_status(job: object) -> str:
    return str(_job_field(job, "status", "")).strip().lower().replace("-", "_")


def _job_id(job: object) -> str | None:
    value = _job_field(job, "id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _job_urls(job: object) -> tuple[str, ...]:
    values: list[str] = []
    for name in ("url", "video_url", "download_url", "content_url", "output_url", "result_url"):
        value = _job_field(job, name)
        if isinstance(value, str) and value and value not in values:
            values.append(value)
    return tuple(values)


def _endpoint_unsupported(exc: BaseException) -> bool:
    status_code = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status_code is None and response is not None:
        status_code = getattr(response, "status_code", None)
    return status_code in {404, 405, 501}


def _build_openai_client() -> AsyncOpenAI:
    profile = get_provider_profile(current_config().VIDEO_MODEL_PROVIDER)
    if str(profile.get("type", "")).strip().lower() != "openai":
        raise ValueError("video_model_provider 必须引用 type = 'openai' 的 provider")
    base_url = resolve_openai_base_url(profile.get("base_url"))
    endpoint = urlsplit(base_url)
    if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
        raise ValueError("视频 provider 必须配置兼容网关的 HTTP(S) base_url")
    if endpoint.hostname.rstrip(".").lower() == OPENAI_API_HOST:
        raise ValueError("OpenAI 官方视频接口已停用，视频生成需要兼容网关")
    return AsyncOpenAI(
        api_key=str(profile.get("api_key", "")), base_url=base_url, max_retries=0,
        http_client=DefaultAsyncHttpxClient(follow_redirects=False),
    )


async def _create_video_job(
    client: AsyncOpenAI,
    prompt: str,
    *,
    image: MediaReference | bytes | None,
    video: MediaReference | bytes | None,
):
    video_ref = _coerce_media_reference(
        video,
        default_mime_type=_guess_video_mime_type(video) if isinstance(video, bytes) else "video/mp4",
    )
    snapshot = current_config()
    if video_ref is not None:
        reference = _file_tuple(video_ref, stem="reference")
        try:
            return await client.videos.edit(  # ty: ignore[deprecated]
                prompt=prompt, video=reference
            )
        except Exception as exc:
            # A number of OpenAI-compatible gateways expose video editing on
            # POST /videos and accept the reference as input_reference instead
            # of implementing the older /videos/edits route.
            if not _endpoint_unsupported(exc):
                raise
            options = VideoCreateParams(prompt=prompt, model=snapshot.VIDEO_MODEL)
            options["input_reference"] = cast(InputReference, reference)
            return await client.videos.create(**options)  # ty: ignore[deprecated]

    image_ref = _coerce_media_reference(
        image,
        default_mime_type=_guess_image_mime_type(image) if isinstance(image, bytes) else "image/jpeg",
    )
    options = VideoCreateParams(prompt=prompt, model=snapshot.VIDEO_MODEL)
    if image_ref is not None:
        options["input_reference"] = cast(InputReference, _file_tuple(image_ref, stem="reference"))
    size = str(snapshot.VIDEO_SIZE).strip()
    if size:
        options["size"] = cast(VideoSize, size)
    seconds = str(snapshot.VIDEO_SECONDS).strip()
    if seconds:
        options["seconds"] = cast(VideoSeconds, seconds)
    return await client.videos.create(**options)  # ty: ignore[deprecated]


async def _poll_video_job(client: AsyncOpenAI, job):
    snapshot = current_config()
    timeout_seconds = snapshot.VIDEO_POLL_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(timeout_seconds if timeout_seconds > 0 else None):
            while _job_status(job) in _PENDING_STATUSES:
                job_id = _job_id(job)
                if job_id is None:
                    logger.warning("视频网关返回待处理任务但缺少 id")
                    return None
                await asyncio.sleep(max(0, snapshot.VIDEO_POLL_INTERVAL_SECONDS))
                job = await client.videos.retrieve(job_id)  # ty: ignore[deprecated]
    except TimeoutError:
        logger.warning("视频网关轮询超时: timeout=%ss", timeout_seconds)
        return None

    status = _job_status(job)
    if not status and (
        _job_urls(job)
        or any(_inline_video(_job_field(job, name)) for name in ("b64_json", "video_base64", "base64", "content"))
    ):
        return job
    if status not in _COMPLETED_STATUSES:
        error = _job_field(job, "error") or _job_field(job, "last_error")
        logger.warning(f"视频生成失败: status={status or 'unknown'}, error={error}")
        return None
    return job


async def _download_video_content(client: AsyncOpenAI, job_id: str) -> bytes:
    data = bytearray()
    async with client.videos.with_streaming_response.download_content(job_id) as response:
        async for chunk in response.iter_bytes(chunk_size=65536):
            if len(data) + len(chunk) > MAX_BYTES:
                raise ValueError("视频超过大小限制")
            data.extend(chunk)
    return bytes(data)


def _inline_video(encoded: object) -> bytes | None:
    if not isinstance(encoded, str) or not encoded:
        return None
    if encoded.startswith("data:"):
        _header, separator, encoded = encoded.partition(",")
        if not separator or ";base64" not in _header:
            return None
    if len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        logger.warning("视频网关返回了无效的 base64 内容")
        return None
    return raw if 0 < len(raw) <= MAX_BYTES else None


async def _fetch_video_url(url: str) -> bytes | None:
    try:
        fetcher = PublicFetcher(
            get_http_client("video_service"), Path("cache/video"), fake_ip_fallback=current_config().MESSAGE_MEDIA_FAKE_IP_FALLBACK,
        )
        raw, _mime = await fetcher.get(url, limit=MAX_BYTES)
        return raw or None
    except Exception as exc:
        logger.warning("下载视频来源失败: %s", failure_reason(exc))
        return None


async def _download_video_content_result(client: AsyncOpenAI, job_id: str | None) -> tuple[bytes | None, str | None]:
    if not job_id:
        return None, None
    try:
        return await _download_video_content(client, job_id), None
    except APIStatusError as exc:
        if exc.response.is_redirect and (location := exc.response.headers.get("location")):
            return None, urljoin(str(exc.request.url), location)
        logger.warning("视频网关内容接口返回 HTTP %s", exc.status_code)
    except Exception as exc:
        logger.warning("读取视频网关内容失败: %s", type(exc).__name__)
    return None, None


async def _video_result(client: AsyncOpenAI, job) -> VideoGenerationResult | None:
    raw, redirect = await _download_video_content_result(client, _job_id(job))
    if raw:
        return VideoGenerationResult(raw=raw)

    for encoded in (
        _job_field(job, "b64_json"),
        _job_field(job, "video_base64"),
        _job_field(job, "base64"),
    ):
        if raw := _inline_video(encoded):
            return VideoGenerationResult(raw=raw)

    if raw := _inline_video(_job_field(job, "content")):
        return VideoGenerationResult(raw=raw)

    for url in (redirect, *_job_urls(job)):
        if not isinstance(url, str) or not url:
            continue
        if raw := _inline_video(url):
            return VideoGenerationResult(raw=raw)
        if raw := await _fetch_video_url(url):
            return VideoGenerationResult(raw=raw)

    logger.warning("OpenAI 视频 API 响应缺少可发送的视频内容")
    return None


async def generate_video(
    prompt: str,
    *,
    image: MediaReference | bytes | None = None,
    video: MediaReference | bytes | None = None,
) -> VideoGenerationResult | None:
    snapshot = current_config()
    if not snapshot.VIDEO_MODEL:
        logger.warning("VIDEO_MODEL 未配置，视频请求失败")
        return None

    logger.info("调用兼容视频网关, model=%s, prompt_length=%s", snapshot.VIDEO_MODEL, len(prompt))
    client: AsyncOpenAI | None = None
    try:
        client = _build_openai_client()
        job = await _create_video_job(client, prompt, image=image, video=video)
        # This client is local to one job. Only status and content GETs follow submission.
        client.max_retries = DEFAULT_MAX_RETRIES
        if completed := await _poll_video_job(client, job):
            return await _video_result(client, completed)
        return None
    except ValueError as exc:
        logger.warning("视频网关配置或结果无效: %s", exc)
        return None
    except Exception as exc:
        logger.warning("调用兼容视频网关失败: %s", type(exc).__name__)
        return None
    finally:
        if client is not None:
            await client.close()
