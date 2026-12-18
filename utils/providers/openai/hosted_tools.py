"""Collect Responses tool outputs for delivery at the end of the current turn."""

import logging
import re
import time
from pathlib import PurePosixPath

import httpx2
from openai import APIError

from utils.agent_context import FrontierRuntimeContext
from utils.agent_protocol import AgentArtifact
from utils.configs import EnvConfig
from utils.media import detect_mime_type
from utils.media_access import has_media_permission
from utils.paint_service import agent_paint_rate_limiter
from utils.providers.web_search import HostedTools, HostedToolsMiddleware

logger = logging.getLogger(__name__)
_MAX_FILE_BYTES = 20_000_000
_MAX_FILES = 4
_RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]+")


def _current_outputs(messages):
    outputs = []
    for message in reversed(messages):
        if getattr(message, "type", None) == "human" and not message.additional_kwargs.get("lc_source"):
            break
        if getattr(message, "type", None) == "ai" and getattr(message, "response_metadata", {}).get("model_provider") == "openai":
            outputs.append(message.content_blocks)
    return outputs[::-1]


def _container_files(outputs):
    containers = {
        block.get("extras", {}).get("container_id")
        for blocks in outputs for block in blocks
        if block.get("type") == "server_tool_call" and block.get("name") == "code_interpreter"
    }
    files = {}
    for block in outputs[-1]:
        for annotation in block.get("annotations", ()):
            citation = annotation.get("value", annotation)
            if citation.get("type") != "container_file_citation":
                continue
            container, file_id = citation.get("container_id"), citation.get("file_id")
            if not all(isinstance(key, str) and _RESOURCE_ID.fullmatch(key) for key in (container, file_id)):
                continue
            if container in containers:
                name = PurePosixPath(str(citation.get("filename") or file_id).replace("\\", "/")).name
                files[container, file_id] = name or file_id
    return files


async def _download_file(client, container, file_id, name, limit):
    stream = client.containers.files.content.with_streaming_response.retrieve(file_id, container_id=container)
    async with stream as response:
        data = bytearray()
        async for chunk in response.iter_bytes():
            if len(data) + len(chunk) > limit:
                raise ValueError("container file exceeds the turn's download budget")
            data.extend(chunk)
    raw = bytes(data)
    if not raw:
        raise ValueError("empty container file")
    mime = detect_mime_type(raw, kind="file", file_name=name)
    return AgentArtifact(kind="file", data=raw, mime_type=mime, name=name)


class OpenAIHostedTools(HostedTools):
    def _prepare_call(self, request):
        request = self._request_with_tools(request)
        if not any(tool["type"] == "image_generation" for tool in self.tool_specs):
            return request, None
        context = request.runtime.context
        if isinstance(context, FrontierRuntimeContext) and has_media_permission(context.user_id, context.group_id, policy=EnvConfig):
            stamp = time.time()
            if agent_paint_rate_limiter.check(
                context.user_id, now=stamp, max_requests=EnvConfig.PAINT_RATE_LIMIT_MAX_REQUESTS,
                window_seconds=EnvConfig.PAINT_RATE_LIMIT_WINDOW_SECONDS,
            ).allowed:
                return request, (context.user_id, stamp)
        return request.override(tools=[
            tool for tool in request.tools if not isinstance(tool, dict) or tool.get("type") != "image_generation"
        ]), None

    @staticmethod
    def _settle(reservation, response):
        # A timeout or cancellation can follow a billable server-side execution.
        if reservation is None or response is None:
            return
        result = getattr(response, "model_response", response)
        messages = getattr(result, "result", [result])
        used = any(
            block.get("type") in {"image_generation_call", "image"}
            for msg in messages if getattr(msg, "type", None) == "ai"
            for blocks in (msg.content, msg.additional_kwargs.get("tool_outputs", ()))
            if isinstance(blocks, (list, tuple))
            for block in blocks if isinstance(block, dict)
        )
        if not used:
            agent_paint_rate_limiter.release_unused(*reservation)

    async def additional_artifacts(self, model, messages) -> list[AgentArtifact]:
        outputs = _current_outputs(messages)
        if not outputs:
            return []
        artifacts = []
        remaining = _MAX_FILE_BYTES
        for (container, file_id), name in list(_container_files(outputs).items())[:_MAX_FILES]:
            try:
                client = getattr(model, "root_async_client", None) or model.client
                artifact = await _download_file(client, container, file_id, name, remaining)
            except (APIError, httpx2.HTTPError, ValueError) as exc:
                logger.warning("下载 OpenAI 容器文件失败：%s", type(exc).__name__)
                continue
            artifacts.append(artifact)
            remaining -= len(artifact.data)
        return artifacts


class OpenAIHostedToolsMiddleware(OpenAIHostedTools, HostedToolsMiddleware):
    def wrap_model_call(self, request, handler):
        request, reservation = self._prepare_call(request)
        response = handler(request)
        self._settle(reservation, response)
        return response

    async def awrap_model_call(self, request, handler):
        request, reservation = self._prepare_call(request)
        response = await handler(request)
        self._settle(reservation, response)
        return response
