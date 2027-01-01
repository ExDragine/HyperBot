# ruff: noqa: S101

from types import SimpleNamespace

import pytest

from core.adapters.milky import document_parsing
from core.infrastructure.configs import DocumentParsingConfig


@pytest.mark.asyncio
async def test_parse_staged_files_injects_bounded_page_text(monkeypatch, tmp_path):
    path = tmp_path / "report.pdf"
    path.write_bytes(b"pdf")
    staged = SimpleNamespace(local_path=path, file_name="report.pdf", file_size=3)
    settings = DocumentParsingConfig(enabled=True, max_text_chars=256)
    first_page = "第一页" * 100

    async def fake_ocr(data, file_name, *, provider, purpose):
        assert data == b"pdf"
        assert file_name == "report.pdf"
        assert provider == "deepseek"
        assert purpose == "text_recognition"
        return {"page_count": 2, "pages": [{"index": 0, "text": first_page}, {"index": 1, "text": "第二页"}]}

    monkeypatch.setattr(document_parsing, "ocr_file", fake_ocr)
    text, parsed = await document_parsing.parse_staged_files([staged], settings)

    assert "report.pdf" in text
    assert "第一页" in text
    assert "第二页" not in text
    assert len(parsed[0].text) == settings.max_text_chars
    assert parsed[0].page_count == 2


@pytest.mark.asyncio
async def test_parse_staged_files_skips_unsupported_files(monkeypatch, tmp_path):
    path = tmp_path / "archive.zip"
    path.write_bytes(b"zip")
    staged = SimpleNamespace(local_path=path, file_name="archive.zip", file_size=3)

    async def fail(*args, **kwargs):
        raise AssertionError("unsupported file must not reach OCR")

    monkeypatch.setattr(document_parsing, "ocr_file", fail)
    text, parsed = await document_parsing.parse_staged_files(
        [staged], DocumentParsingConfig(enabled=True)
    )

    assert text == ""
    assert parsed == ()


@pytest.mark.asyncio
async def test_budget_stops_before_reading_the_next_file(monkeypatch, tmp_path):
    calls = []

    async def fake_ocr(_data, name, **kwargs):
        calls.append(name)
        return {"pages": [{"text": "a" * 300}]}

    monkeypatch.setattr(document_parsing, "ocr_file", fake_ocr)
    path = tmp_path / "report.pdf"
    path.write_bytes(b"pdf")
    item = SimpleNamespace(local_path=path, file_name=path.name, file_size=3)
    _, docs = await document_parsing.parse_staged_files([item] * 3, DocumentParsingConfig(max_text_chars=256))
    assert calls == [path.name]
    assert len(docs) == 1 and len(docs[0].text) == 256


@pytest.mark.asyncio
async def test_ocr_keeps_other_files_and_handles_bad_page_metadata(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from core.infrastructure.http_client import ConnectError

    items = []
    for i in range(3):
        path = tmp_path / f"{i}.pdf"
        path.write_bytes(b"pdf")
        items.append(SimpleNamespace(local_path=path, file_name=path.name, file_size=3))
    mock = AsyncMock(side_effect=[
        {"pages": [{"index": "bad", "text": "first"}], "page_count": "bad"},
        ConnectError("offline"),
        {"pages": [{"text": "last"}]},
    ])
    monkeypatch.setattr(document_parsing, "ocr_file", mock)
    _, docs = await document_parsing.parse_staged_files(items, DocumentParsingConfig())
    assert [(d.file_name, d.page_count) for d in docs] == [("0.pdf", 1), ("2.pdf", 1)]
    assert docs[0].text == "[第 1 页]\nfirst"
