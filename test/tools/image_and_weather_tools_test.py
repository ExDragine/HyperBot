# ruff: noqa: S101

import base64
from unittest.mock import AsyncMock

import pytest

from core.capabilities.tool_registry import ToolFailure
from core.contracts import AgentArtifact
from core.contracts.agent_context import AgentContext
from test.configuration import overrides


def _tiny_png_data_url(raw: bytes = b"current-image") -> str:
    return f"data:image/png;base64,{base64.b64encode(raw).decode()}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("module", "service"), [("paint", "paint"), ("video", "generate_video")])
async def test_media_tool_distinguishes_missing_configuration_from_missing_result(
    load_tool_module, monkeypatch, module, service,
):
    mod = load_tool_module(module)
    submit = AsyncMock(return_value=None)
    run = getattr(mod, f"get_{module}")
    monkeypatch.setattr(mod, service, submit)
    monkeypatch.setattr(overrides(), f"{module.upper()}_MODULE_ENABLED", True)
    model = f"{module.upper()}_MODEL"
    monkeypatch.setattr(overrides(), model, "")
    failure, attachment = await run("draw", context=AgentContext("10001"))
    assert isinstance(failure, ToolFailure) and failure.cause is None and attachment is None
    submit.assert_not_awaited()

    monkeypatch.setattr(overrides(), model, "offline")
    failure, attachment = await run("draw", context=AgentContext("10001"))
    assert isinstance(failure, ToolFailure) and failure.cause is not None and attachment is None
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_paint_generate_uses_shared_paint_service(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")
    captured = {}

    async def fake_paint(prompt, reference_images):
        captured["prompt"] = prompt
        captured["reference_images"] = reference_images
        return b"img"

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True, raising=False)
    text, artifact = await mod.get_paint("a cat")

    assert captured == {"prompt": "a cat", "reference_images": []}
    assert "成功生成图片" in text
    assert artifact == AgentArtifact("image", b"img", "image/png")


@pytest.mark.asyncio
async def test_get_paint_returns_direct_artifact(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")

    async def fake_paint(_prompt, _reference_images):
        return b"img"

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True, raising=False)

    text, artifact = await mod.get_paint("a cat")

    assert artifact.data == b"img"
    assert "已加入本轮回复，将自动发送" in text
    assert "无需再调用 send_image 或 send_file" in text


@pytest.mark.asyncio
async def test_get_paint_edit_uses_images_from_latest_user_message(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")
    captured = {}
    history_image = _tiny_png_data_url(b"history-image")
    current_image = _tiny_png_data_url(b"current-image")
    quoted_image = _tiny_png_data_url(b"quoted-image")
    state = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "old"},
                    {"type": "image_url", "image_url": {"url": history_image}},
                ],
            },
            {
                "role": "assistant",
                "content": "ok",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "把当前和引用图片融合"},
                    {"type": "image_url", "image_url": {"url": quoted_image}},
                    {"type": "image_url", "image_url": {"url": current_image}},
                ],
            },
        ],
    }

    async def fake_paint(prompt, reference_images):
        captured["prompt"] = prompt
        captured["reference_images"] = reference_images
        return b"edited"

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True, raising=False)

    text, artifact = await mod.get_paint("watercolor style", mode="edit", context=AgentContext("10001"), state=state)

    assert captured["prompt"] == "watercolor style"
    assert captured["reference_images"] == [b"quoted-image", b"current-image"]
    assert b"history-image" not in captured["reference_images"]
    assert "成功编辑图片" in text
    assert artifact.data == b"edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("injected", [False, True])
async def test_get_paint_automatically_edits_attached_images(load_tool_module, monkeypatch, injected):
    mod = load_tool_module("paint")
    references = [b"current-original", b"quoted-original"]
    state = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": _tiny_png_data_url(raw)}} for raw in references
    ]}]}
    if injected:
        state["image_inputs"] = references
        state["messages"] = [{"role": "user", "content": "image stored as a blob"}]
    state["messages"].append({
        "role": "user", "content": "composition instructions", "context_source": "pinned_skill",
    })
    captured = []

    async def fake_paint(prompt, reference_images):
        captured.append((prompt, reference_images))
        return b"edited"

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True)

    text, artifact = await mod.get_paint("change only the background", context=AgentContext("10001"), state=state)

    assert captured == [("change only the background", references)]
    assert "成功编辑图片" in text and artifact.data == b"edited"


@pytest.mark.asyncio
async def test_get_paint_explicit_edit_prefers_all_original_inputs(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")
    captured = []

    async def fake_paint(_prompt, reference_images):
        captured.extend(reference_images)
        return b"edited"

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True)
    text, artifact = await mod.get_paint("edit", mode="edit", context=AgentContext("10001"), state={
        "image_inputs": [b"current-original", b"quoted-original"],
        "messages": [{"role": "user", "content": [{
            "type": "image_url", "image_url": {"url": _tiny_png_data_url(b"converted-preview")},
        }]}],
    })

    assert captured == [b"current-original", b"quoted-original"]
    assert "成功编辑图片" in text and artifact is not None


@pytest.mark.asyncio
async def test_get_paint_explicit_generation_can_ignore_attachments(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")
    captured = []

    async def fake_paint(_prompt, reference_images):
        captured.append(reference_images)
        return b"new"

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True)
    text, artifact = await mod.get_paint("a separate new image", mode="generate", context=AgentContext("10001"), state={
        "image_inputs": [b"attachment"], "messages": [],
    })

    assert captured == [[]]
    assert "成功生成图片" in text and artifact.data == b"new"


@pytest.mark.asyncio
async def test_get_paint_edit_without_images_fails_before_service_call(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")

    async def fake_paint(_prompt, _reference_images):
        raise AssertionError("paint should not be called without reference images")

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True, raising=False)

    text, artifact = await mod.get_paint("watercolor style", mode="edit", context=AgentContext("10001"), state={"messages": []})

    assert "没有可编辑的图片" in text
    assert artifact is None


@pytest.mark.asyncio
async def test_get_paint_respects_disabled_paint_module(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")

    async def fake_paint(_prompt, _reference_images):
        raise AssertionError("paint should not be called while disabled")

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", False, raising=False)

    text, artifact = await mod.get_paint("a cat")

    assert "绘画功能未启用" in text
    assert artifact is None


@pytest.mark.asyncio
async def test_get_paint_rate_limits_by_injected_user_id(load_tool_module, monkeypatch):
    mod = load_tool_module("paint")

    async def fake_paint(_prompt, _reference_images):
        raise AssertionError("paint should not be called while rate limited")

    class DenyLimiter:
        def check(self, user_id, *, now, max_requests, window_seconds):
            assert user_id == "10001"
            assert max_requests == 3
            assert window_seconds == 600
            return mod.PaintRateLimitResult(False, 42)

    monkeypatch.setattr(mod, "paint", fake_paint)
    monkeypatch.setattr(mod, "paint_rate_limiter", DenyLimiter())
    monkeypatch.setattr(overrides(), "PAINT_MODULE_ENABLED", True, raising=False)
    monkeypatch.setattr(overrides(), "PAINT_RATE_LIMIT_MAX_REQUESTS", 3, raising=False)
    monkeypatch.setattr(overrides(), "PAINT_RATE_LIMIT_WINDOW_SECONDS", 600, raising=False)

    text, artifact = await mod.get_paint("a cat", context=AgentContext("10001"), state={"messages": []})

    assert "画得太快了" in text
    assert "42 秒后再试" in text
    assert artifact is None


def test_get_paint_tool_schema_hides_injected_state(load_tool_module):
    mod = load_tool_module("paint")
    from core.runtime.pydantic_tools import native_tool
    args = native_tool(mod.get_paint, None).tool_def.parameters_json_schema["properties"]

    assert "prompt" in args
    assert "mode" in args
    assert "state" not in args


@pytest.mark.asyncio
async def test_china_earthquake_tool_returns_plain_text(load_tool_module, monkeypatch):
    mod = load_tool_module("earthquake", skill="weather-hazards")

    class FixedDateTime(mod.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 7, 14, 12, tzinfo=tz)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "message": "",
                "code": 0,
                "data": [
                    {
                        "oriTime": "2026-07-13 07:27:48",
                        "locName": "四川宜宾市高县",
                        "magnitude": 3.8,
                        "focDepth": 5.0,
                    },
                    {
                        "oriTime": "2026-07-13 05:02:08",
                        "locName": "四川宜宾市高县",
                        "magnitude": 3.9,
                        "focDepth": 6.0,
                    },
                ],
            }

    class Client:
        async def get(self, url, *, params):
            assert url == "https://www.cenc.ac.cn/prodlaunch-web-backend/open/data/catalogs"
            assert params == {
                "orderBy": "id",
                "isAsc": "false",
                "startMg": 3,
                "endMg": 10,
                "startTime": "2026-06-14 00:00:00",
                "endTime": "2026-07-14 23:59:59",
                "locationRange": 1,
            }
            return Response()

    monkeypatch.setattr(mod, "datetime", FixedDateTime)
    monkeypatch.setattr(mod, "get_http_client", lambda _name: Client())

    result = await mod.get_china_earthquake()

    assert result == (
        "中国地震台网最近地震信息（2 条）：\n"
        "1. 2026-07-13 07:27:48｜四川宜宾市高县｜M3.8｜深度 5 千米\n"
        "2. 2026-07-13 05:02:08｜四川宜宾市高县｜M3.9｜深度 6 千米"
    )
    assert not hasattr(mod, "get_japan_earthquake")


@pytest.mark.asyncio
async def test_usgs_significant_earthquakes_returns_plain_text(load_tool_module, monkeypatch):
    mod = load_tool_module("earthquake", skill="weather-hazards")

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "type": "FeatureCollection",
                "features": [
                    {
                        "properties": {
                            "mag": 6.3,
                            "place": "southeast of the Loyalty Islands",
                            "time": 0,
                            "sig": 611,
                            "alert": "green",
                            "tsunami": 0,
                        },
                        "geometry": {"coordinates": [171.5, -22.8, 10]},
                    },
                    {
                        "properties": {
                            "mag": 7.5,
                            "place": "20 km ESE of Yumare, Venezuela",
                            "time": 1000,
                            "sig": 2646,
                            "alert": "red",
                            "tsunami": 1,
                        },
                        "geometry": {"coordinates": [-68.5, 10.5, 7.55]},
                    },
                ],
            }

    class Client:
        async def get(self, url):
            assert url == mod.USGS_SIGNIFICANT_MONTH_URL
            return Response()

    monkeypatch.setattr(mod, "get_http_client", lambda _name: Client())

    result = await mod.get_usgs_significant_earthquakes()

    assert result == (
        "USGS 过去一个月重大地震（2 条，时间均为北京时间）：\n"
        "1. 1970-01-01 08:00:01｜20 km ESE of Yumare, Venezuela｜M7.5｜深度 7.55 千米｜"
        "显著性 2646｜PAGER 红色｜海啸标记：有\n"
        "2. 1970-01-01 08:00:00｜southeast of the Loyalty Islands｜M6.3｜深度 10 千米｜"
        "显著性 611｜PAGER 绿色｜海啸标记：无"
    )


def test_available_china_radar_areas(load_tool_module):
    mod = load_tool_module("radar", skill="weather-hazards")

    result = mod.get_available_china_radar_areas()

    assert result.startswith(f"可用雷达地区（{len(mod.areas)} 个）：")
    assert "全国及分区：全国、华北、东北、华东、华中、华南、西南、西北" in result
    assert "省、市及雷达站：" in result
    assert all(area in result for area in mod.areas)


@pytest.mark.asyncio
async def test_radar_tool(load_tool_module, monkeypatch):
    mod = load_tool_module("radar", skill="weather-hazards")

    async def ok(_area):
        return "https://img/radar.png"

    monkeypatch.setattr(mod, "china_static_radar", ok)
    text, artifact = await mod.get_static_china_radar("北京")
    assert "成功获取" in text
    assert artifact.url == "https://img/radar.png"

    async def none_url(_area):
        return None

    monkeypatch.setattr(mod, "china_static_radar", none_url)
    text2, artifact2 = await mod.get_static_china_radar("未知地区")
    assert "找不到" in text2
    assert artifact2 is None


@pytest.mark.asyncio
async def test_satellite_tools(load_tool_module, monkeypatch):
    mod = load_tool_module("satellite", skill="weather-hazards")

    class DummyResp:
        content = b"video"

        def raise_for_status(self):
            return None

    class DummyClient:
        async def get(self, *_args, **_kwargs):
            return DummyResp()

    monkeypatch.setattr(mod, "get_http_client", lambda _name: DummyClient())

    image_text, image_artifact = await mod.get_fy4b_satellite_image("china")
    assert image_text == "成功获取FY4B 中国区域真彩色云图"
    assert image_artifact.kind == "image"
    assert image_artifact.url == "https://img.nsmc.org.cn/CLOUDIMAGE/FY4B/AGRI/GCLR/FY4B_REGC_GCLR.JPG"

    sandwich_text, sandwich_artifact = await mod.get_fy4b_satellite_image("sandwich")
    assert sandwich_text == "成功获取FY4B 全盘三明治云图"
    assert sandwich_artifact.kind == "image"
    assert sandwich_artifact.url == "https://img.nsmc.org.cn/CLOUDIMAGE/FY4B/AGRI/SWCI/FY4B_DISK_SWCI.JPG"

    text, artifact = await mod.get_fy4b_cloud_map("china", "72h")
    assert text == "成功获取china地区的卫星云图动画（最近72小时）"
    assert artifact.kind == "video"

    text2, artifact2 = await mod.get_fy4b_geos_cloud_map("MOS", "24h")
    assert text2.startswith("成功获取FY4B卫星全地球视角云图视频")
    assert artifact2.kind == "video"

    invalid = await mod.get_fy4b_geos_cloud_map("BAD", "24h")
    assert isinstance(invalid.content, mod.ToolFailure)
    assert invalid.artifact is None

    DummyResp.content = b""
    for empty in (await mod.get_fy4b_cloud_map("china", "72h"), await mod.get_fy4b_geos_cloud_map("MOS", "24h")):
        assert isinstance(empty.content, mod.ToolFailure)
        assert empty.artifact is None

    text3, artifact3 = await mod.get_himawari_satellite_image()
    assert "成功获取Himawari静止气象卫星最新可见光合成图像" in text3
    assert artifact3.kind == "image"


@pytest.mark.asyncio
async def test_weather_tools(load_tool_module, monkeypatch):
    mod = load_tool_module("mars_weather", skill="space-weather")

    class MarsResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"descriptions": ["cold", "windy"]}

    class MarsClient:
        async def get(self, *_args, **_kwargs):
            return MarsResp()

    monkeypatch.setattr(mod, "get_http_client", lambda _name: MarsClient())
    mars = await mod.mars_weather()
    assert "火星天气" in mars

    wind_map = load_tool_module("wind_map", skill="weather-hazards")
    text, artifact = await wind_map.get_wind_map("wind_shear")
    assert text.startswith("获取成功")
    assert artifact.kind == "image"
