# ruff: noqa: S101
"""Exercise a real Pydantic AI model/tool/model cycle without network calls."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("group", [False, True])
def test_real_tool_images_are_normalized_before_next_model_call(tmp_path, group):
    script = r'''
import asyncio
import base64
import sys
from io import BytesIO
sys.path.insert(0, sys.argv[1])
from PIL import Image
from test.integration.scripted_model import answer, scripted_model, exercise, images, pai
from core.runtime.media_inputs import MediaInputs
from core.runtime.pydantic_messages import _feedback
from core.runtime.pydantic_tools import LocalResult
from core.contracts.transcript import TurnMessage
from core.contracts.agent_context import AgentContext
from core.capabilities.tool_registry import tool
from core.runtime import inputs
from core.media import inline_media_bytes

inputs.model_supports = lambda *args, **kwargs: True
raw = BytesIO()
Image.new("RGB", (4, 4), "red").save(raw, format="BMP")
block = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(raw.getvalue()).decode()}}
seen = []
@tool
def read_test_image() -> list:
    """Read an image for the model."""
    return [block]

async def main():
    receipt = TurnMessage(role="tool", name="read_test_image", tool_call_id="read-1",
                          content=["kept", "removed"], artifact="local")
    trimmed = pai.ToolReturnPart(tool_name="read_test_image", tool_call_id="read-1",
                                 content=["kept"], metadata=LocalResult(receipt))
    visible, = _feedback(trimmed)
    assert "removed" not in visible.text and "kept" in visible.text and visible.artifact == "local"
    assert receipt.content == ["kept", "removed"]
    model = scripted_model(observe=lambda names, parts: seen.append(parts), responses=[
        answer(content="", tool_calls=[{"name": "read_test_image", "args": {}, "id": "read-1"}]),
        answer(content="done"),
    ])

    group = sys.argv[2] == "True"
    from core.runtime.workspace import prepare_workspace
    root, memory = prepare_workspace("sandbox", "group-123" if group else "dm-123")
    result = await exercise(model, [read_test_image], prompt="read the image",
        context=AgentContext("123", 123 if group else None, None, root), memory=memory,
        policies=[MediaInputs("test", max_images=4, max_bytes=1024 * 1024)])
    assert result["messages"][-1].text == "done"
    assert len(seen) == 2
    tool = next(part for part in seen[-1] if isinstance(part, pai.ToolReturnPart))
    [picture] = images([tool])
    data, mime = picture.data, picture.media_type
    assert tool.tool_call_id == "read-1" and mime == "image/jpeg"
    with Image.open(BytesIO(data)) as image:
        image.load()
        assert image.format == "JPEG"
    original = next(message for message in result["messages"] if message.role == "tool")
    assert inline_media_bytes(original.content[0])[0] == raw.getvalue()
asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2]), str(group)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("case", ["latest_image", "byte_budget", "no_vision"])
def test_real_read_file_respects_media_boundary(tmp_path, case):
    script = r'''
import asyncio
import sys
from io import BytesIO
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PIL import Image
from test.integration.scripted_model import answer, scripted_model, exercise, images, pai
from core.runtime.media_inputs import MediaInputs
from core.contracts.agent_context import AgentContext
from core.runtime import inputs

case = sys.argv[2]
inputs.model_supports = lambda *args, **kwargs: case != "no_vision"
root = Path("workspace").resolve()
root.mkdir()
for name, color in [("old.png", "red"), ("new.png", "blue")]:
    Image.new("RGB", (4, 4), color).save(root / name)
seen = []

async def main():
    model = scripted_model(observe=lambda names, parts: seen.append(parts), responses=[
        answer(content="", tool_calls=[{"name": "read_file", "args": {"path": "/old.png"}, "id": "old"}]),
        answer(content="", tool_calls=[{"name": "read_file", "args": {"path": "/new.png"}, "id": "new"}]),
        answer(content="done"),
    ])
    memory = Path("memory/test")
    memory.mkdir(parents=True)
    result = await exercise(model, [], prompt="Compare the two files",
        context=AgentContext("test", None, None, str(root)), memory=memory,
        policies=[MediaInputs("test", max_images=1, max_bytes=1 if case == "byte_budget" else 1024 * 1024)])
    assert result["messages"][-1].text == "done"
    assert len(seen) == 3
    if case == "latest_image":
        first = images(seen[1])
        assert len(first) == 1, str(seen[1])[-6000:]
        data, mime = first[0].data, first[0].media_type
        assert mime == "image/png" and data == (root / "old.png").read_bytes()
        latest = images(seen[2])
        assert len(latest) == 1
        data, mime = latest[0].data, latest[0].media_type
        assert mime == "image/png" and data == (root / "new.png").read_bytes()
    else:
        assert not images(seen[1]) and not images(seen[2])
        notice = "不支持视觉" if case == "no_vision" else "媒体未内联"
        assert notice in str(seen[2])
    assert [m.tool_call_id for m in seen[2] if isinstance(m, pai.ToolReturnPart)] == ["old", "new"]
    assert (root / "old.png").read_bytes()[:4] == b"\x89PNG"
    assert [m.tool_call_id for m in result["messages"] if m.role == "tool"] == ["old", "new"]
asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2]), case],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_message_tool_stages_other_members_image_then_read_file_reaches_model(tmp_path):
    script = r'''
import asyncio
import importlib.util
import json
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
repo = Path(sys.argv[1])
sys.path.insert(0, str(repo))
import nonebot
nonebot.init(driver="nonebot.drivers.fastapi:Driver", log_level="WARNING")
from PIL import Image
from test.integration.scripted_model import answer, scripted_model, exercise, images, pai
from core.runtime.media_inputs import MediaInputs
from core.contracts.agent_context import AgentContext
from core.runtime.pydantic_tools import native_tool
from core.contracts import ConversationRef
from core.runtime import inputs
from core.infrastructure.database import MessageDatabase
from core.adapters.milky import reply_context
from core.adapters.milky.message_normalizer import NORMALIZED_VERSION

# Import the real decorated tool without initializing unrelated tool discovery.
spec = importlib.util.spec_from_file_location("message_tools_contract", repo / "tools/milky_message.py")
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)
schema = native_tool(mod.get_message, None).tool_def.parameters_json_schema["properties"]
assert {"include_attachments", "attachment_index"} <= schema.keys()
assert "context" not in schema and "state" not in schema

root = Path("sandbox").resolve()
memory = root / "memory/group-123"
memory.mkdir(parents=True)
inputs.model_supports = lambda *args, **kwargs: True
original = BytesIO()
Image.new("RGB", (4, 4), "green").save(original, format="BMP")
downloads = []
async def download(bot, segment):
    downloads.append(segment["data"]["resource_id"])
    return original.getvalue()
reply_context._download_milky_image = download
mod.require_qq_bot = lambda context: SimpleNamespace(self_id="999")
seen = []

def observe(names, parts):
    seen.append(parts)
    if len(seen) == 2:
        result = json.loads(next(m.content for m in reversed(parts) if isinstance(m, pai.ToolReturnPart)))
        assert result["sender_user_id"] == 111 and result["message_seq"] == 77
        item = result["attachments"][0]
        assert item["segment_index"] == 1 and item["status"] == "ready"
        replies[1] = answer(tool_calls=[{"name": "read_file", "args": {"path": item["path"]}, "id": "read-image"}])

replies = []

async def main():
    from core.adapters.milky import storage
    from core.adapters.milky.bindings.milky_services import MilkyServices
    db = storage.messages_db = MessageDatabase()
    await db.insert(
        time=1000, msg_id=77, user_id=111, sender_user_id=111, bot_user_id=999,
        group_id=123, user_name="Alice", role="user", content="Alice's image",
        normalized_version=NORMALIZED_VERSION, normalized_status="complete",
        raw_segments_json=json.dumps([
            {"type": "text", "data": {"text": "look"}},
            {"type": "image", "data": {"resource_id": "alice-picture"}},
        ]),
    )
    replies.extend([
        answer(content="", tool_calls=[{
            "name": "get_message", "args": {"message_scene": "group", "message_seq": 77,
                                             "include_attachments": True, "attachment_index": 1}, "id": "get-image",
        }]), answer(content="placeholder"), answer(content="done"),
    ])
    model = scripted_model(replies, observe=observe)
    context = AgentContext("456", 123, None, str(root), ConversationRef("qq", "999", "group", "123"), qq_services=MilkyServices(), virtual_roots={"/memory/group-123/": str(memory)})
    result = await exercise(model, [mod.get_message], prompt="Explain Alice's image in message 77", memory=memory,
        policies=[MediaInputs("test", max_images=4, max_bytes=1024 * 1024)],
        context=context,
    )
    assert result["messages"][-1].text == "done" and len(seen) == 3
    blocks = images(seen[-1])
    assert len(blocks) == 1, str(seen[-1])[-3000:]
    data, mime = blocks[0].data, blocks[0].media_type
    assert mime == "image/jpeg" and data != original.getvalue()
    assert downloads == ["alice-picture"]
asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
