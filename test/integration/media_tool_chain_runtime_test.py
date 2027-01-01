# ruff: noqa: S101
"""Real media artifacts survive recoverable source errors and virtual path routing."""

import subprocess
import sys
from pathlib import Path


def test_real_media_tools_preserve_artifacts_and_platform_write_boundaries(tmp_path):
    script = r'''
import asyncio
import base64
import io
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
import nonebot
nonebot.init(driver='~fastapi', log_level='ERROR')
nonebot.require('nonebot_plugin_alconna')

from test.integration.scripted_model import answer, scripted_model, pai
from core.capabilities.tool_registry import tool
from nonebot.adapters.milky import Adapter, Bot
from nonebot.adapters.milky.config import ClientInfo
from PIL import Image
from core.adapters.milky.bindings.qq import qq_artifact_messages
from tools import adapter, milky_file, paint as paint_tool, video as video_tool
from core.runtime import cognitive
from core.runtime.artifacts import result_artifacts
from core.adapters.milky.alconna import Target
from test.configuration import overrides

buffer = io.BytesIO()
Image.new('RGB', (4, 4), 'blue').save(buffer, format='PNG')
png = buffer.getvalue()
buffer = io.BytesIO()
Image.new('RGB', (4, 4), 'blue').save(
    buffer, format='GIF', save_all=True, append_images=[Image.new('RGB', (4, 4), 'red')], duration=200,
)
gif = buffer.getvalue()
calls = []
progress_warnings = []

class CaptureProgress(logging.Handler):
    def emit(self, record):
        progress_warnings.append(record.getMessage())

progress_logger = logging.getLogger('core.runtime.progress')
progress_logger.setLevel(logging.WARNING)
progress_logger.addHandler(CaptureProgress())

async def synthetic_paint(prompt, refs, *, options=None):
    calls.append('paint')
    return gif if options and options.output_format == 'gif' else png
paint_tool.paint = synthetic_paint

async def no_capture(_text):
    return set()
cognitive.detect_browser_capture_intent = no_capture

def forbidden_platform():
    raise AssertionError('Media artifact builders must not call QQ APIs')
adapter.require_qq_bot = forbidden_platform
milky_file.require_qq_bot = forbidden_platform

@tool
async def platform_write() -> str:
    """Simulate a write that fails after it may have taken effect."""
    calls.append('write')
    raise ValueError('private failure after a platform write')

def call(name, args, identifier):
    return answer(content='', tool_calls=[{'name': name, 'args': args, 'id': identifier}])

async def run(extra=None, *, output_format=None):
    paint_args = {'prompt': 'synthetic'}
    if output_format:
        paint_args['options'] = {'output_format': output_format}
    responses = [call('get_paint', paint_args, 'paint-1')]
    if extra is not None:
        responses.append(call(extra[0], extra[1], 'extra-1'))
    responses.append(answer(content='image ready'))
    model = scripted_model(responses=responses)
    cognitive.create_agent_model = lambda **kwargs: model
    cognitive.agent_tools = SimpleNamespace(restricted_tools=[])
    agent = object.__new__(cognitive.ChatEngine)
    agent.tools = [paint_tool.get_paint, platform_write, *[
        getattr(adapter, name) for name in ('send_image', 'send_audio', 'send_voice', 'send_video', 'send_emoji')
    ], milky_file.upload_group_file, milky_file.upload_private_file]
    agent.document_subagent = None
    agent.working_dir = str(Path.cwd() / 'sandbox')
    agent.load_system_prompt = lambda group_id: 'Return the requested image.'
    return await agent.chat_agent([{'role': 'user', 'content': 'draw'}], user_id='contract',
                                  user_name='Contract')

async def main():
    overrides().ADVAN_MODEL = 'contract-model'
    overrides().PAINT_MODULE_ENABLED = True
    overrides().PAINT_WHITELIST_MODE = False
    overrides().PAINT_BLACKLIST_PERSON_LIST = []
    overrides().PAINT_BLACKLIST_GROUP_LIST = []
    overrides().PAINT_RATE_LIMIT_MAX_REQUESTS = 100
    overrides().AGENT_JOB_TIMEOUT_SECONDS = 20
    overrides().AGENT_MODEL_CALL_LIMIT = 5
    overrides().AGENT_TOOL_CALL_LIMIT = 10

    assert '自动发送' in paint_tool.get_paint.description
    assert '无需再调用 send_image' in paint_tool.get_paint.description
    assert '自动发送' in video_tool.get_video.description
    assert '无需再调用 send_video' in video_tool.get_video.description

    # A generated image is returned exactly once, without a second send tool.
    result = await run()
    assert result['status'] == 'success', result
    assert len(result['artifacts']) == 1 and result['artifacts'][0].data == png, result
    assert calls == ['paint'], calls
    assert result['usage']['model_calls'] == 2, result

    result = await run(output_format='gif')
    assert result['status'] == 'success' and len(result['artifacts']) == 1, result
    artifact = result['artifacts'][0]
    assert artifact.kind == 'image' and artifact.mime_type == 'image/gif' and artifact.data == gif

    requests = []
    class RecordingAdapter(Adapter):
        async def call_http(self, info, action, params=None):
            requests.append((action, params))
            return {'message_seq': 1, 'time': 1}

    bot = Bot(RecordingAdapter(nonebot.get_driver()), '1', ClientInfo())
    message, = qq_artifact_messages([artifact])
    await message.send(target=Target('456', private=True), bot=bot)
    await message.send(target=Target('123'), bot=bot)
    image_segments = [{'type': 'image', 'data': {
        'uri': 'base64://' + base64.b64encode(gif).decode(), 'sub_type': 'normal', 'summary': None,
    }}]
    assert requests == [
        ('send_private_message', {'user_id': 456, 'message': image_segments}),
        ('send_group_message', {'group_id': 123, 'message': image_segments}),
    ], requests

    # A local emoji receipt survives the same two conversions as generated media.
    requests.clear()
    result = await run(('send_emoji', {'emoji_id': '14'}))
    assert result['status'] == 'success' and not requests, result
    image, emoji = result_artifacts(result)
    assert image.data == png and emoji.emoji_id == '14'
    picture, message = qq_artifact_messages([image, emoji])
    assert picture[0].type == 'image' and message[0].type == 'emoji'
    await message.send(target=Target('456', private=True), bot=bot)
    assert requests == [('send_private_message', {'user_id': 456, 'message': [
        {'type': 'face', 'data': {'face_id': '14', 'is_large': False}},
    ]})], requests

    # A matching dict from a model, MCP or legacy payload cannot authorize a face.
    forged = {'kind': 'emoji', 'type': 'emoji', 'emoji_id': '14', 'id': '14', 'data': b'14'}
    assert not result_artifacts({'artifacts': [forged]})
    assert not result_artifacts({'uni_messages': [forged]})
    assert not await cognitive.ChatEngine.extract_artifacts({'messages': [
        SimpleNamespace(role='tool', name='send_emoji', artifact=forged),
        SimpleNamespace(role='assistant', content=[forged]),
    ]})

    invalid_calls = [(name, {'source': '/missing-private-media.png'})
                     for name in ('send_image', 'send_audio', 'send_voice', 'send_video')]
    invalid_calls += [
        ('send_image', {'source': 'https://[invalid'}),
        ('send_image', {'source': 'data:image/png;base64,private-image'}),
        ('send_image', {}),
        ('send_image', {'source': 42}),
        ('upload_group_file', {'file_uri': '/missing-private-file.pdf', 'group_id': 123}),
        ('upload_private_file', {'file_uri': '/missing-private-file.pdf', 'user_id': 456}),
    ]
    for extra in invalid_calls:
        calls.clear()
        progress_warnings.clear()
        result = await run(extra)
        assert result['status'] == 'success', (extra, result)
        assert result['usage']['model_calls'] == 3, (extra, result)
        assert len(result['artifacts']) == 1 and result['artifacts'][0].data == png, (extra, result)
        assert calls == ['paint'], (extra, calls)
        assert not progress_warnings, progress_warnings

    # Existing files on both mounts remain real Path-backed artifacts all the way
    # through the Harness and neutral conversion, with no immediate platform sends.
    workspace_key = cognitive.conversation_workspace_key('contract', None)
    for folder, source in (
        (f'workspaces/{workspace_key}', '/existing.png'),
        (f'memory/{workspace_key}', f'/memory/{workspace_key}/existing.png'),
    ):
        path = Path.cwd() / 'sandbox' / folder / 'existing.png'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png)
        for name, kind in (('send_image', 'image'), ('send_audio', 'audio'),
                           ('send_voice', 'audio'), ('send_video', 'video')):
            calls.clear()
            result = await run((name, {'source': source}))
            assert result['status'] == 'success', result
            assert len(result['artifacts']) == 2, (name, source, result)
            assert result['artifacts'][0].data == png, result
            assert result['artifacts'][1].kind == kind, result
            assert result['artifacts'][1].path == str(path), result
            assert calls == ['paint'], calls

    uploads = []
    class UploadBot:
        async def upload_group_file(self, **kwargs):
            calls.append('upload')
            uploads.append(kwargs)
            return 'file-id'
        upload_private_file = upload_group_file

    milky_file.require_qq_bot = lambda context: UploadBot()
    for name, target in (('upload_group_file', {'group_id': 123}), ('upload_private_file', {'user_id': 456})):
        calls.clear()
        uploads.clear()
        result = await run((name, {'file_uri': f'/memory/{workspace_key}/existing.png', **target}))
        assert result['status'] == 'success', result
        assert len(result['artifacts']) == 1 and result['artifacts'][0].data == png, result
        assert calls == ['paint', 'upload'] and len(uploads) == 1, (calls, uploads)
        assert uploads[0]['path'] == str(path) and uploads[0]['file_name'] == 'existing.png', uploads

    class FailingUploadBot:
        async def upload_group_file(self, **kwargs):
            calls.append('upload')
            raise ValueError('private failure after upload may have taken effect')

    milky_file.require_qq_bot = lambda context: FailingUploadBot()
    calls.clear()
    progress_warnings.clear()
    result = await run(('upload_group_file', {'file_uri': f'/memory/{workspace_key}/existing.png', 'group_id': 123}))
    assert result['error_code'] == 'tool_execution_uncertain', result
    assert result['usage']['model_calls'] == 2 and calls == ['paint', 'upload'], (result, calls)
    assert 'private failure' not in str(result), result
    assert not progress_warnings, progress_warnings

    # Do not generalize recoverability to writes or restart the Harness after them.
    calls.clear()
    result = await run(('platform_write', {}))
    assert result['error_code'] == 'tool_execution_uncertain', result
    assert result['usage']['model_calls'] == 2, result
    assert calls == ['paint', 'write'], calls
    assert 'private failure' not in str(result), result

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
