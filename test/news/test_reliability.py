# ruff: noqa: S101

import asyncio
import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core.adapters.news.repository import NewsRepository
from core.application.news.config import NewsConfig
from core.application.news.schemas import Edition, NewsPayload, Story, Support
from core.application.news.service import InsufficientEvidence, NewsService
from core.application.news.sources import SourcePool
from test.news.test_core import article


@pytest_asyncio.fixture
async def repo(tmp_path):
    repository = NewsRepository(tmp_path / "news.db")
    await repository.initialize()
    return repository


@pytest.fixture
def edition():
    return Edition("general", dt.datetime(2026, 9, 19, 1, tzinfo=dt.UTC))


def payload(count=2):
    return NewsPayload(top_stories=[
        Story(title=f"story {i}", category="国际", summary="summary", evidence=[
            Support(article_id=str(i), quote=f"exact supported passage {i}"),
        ]) for i in range(count)
    ], worth_reading=[])


def service(repo, *, drafts, attempts=3):
    sources = SimpleNamespace(collect=AsyncMock(return_value=[article(str(i)) for i in range(2)]))
    editor = SimpleNamespace(edit=AsyncMock(side_effect=drafts))
    return NewsService(repo, sources, editor, NewsConfig(
        min_stories=2, target_stories=2, max_generation_attempts=attempts,
    ))


@pytest.mark.asyncio
async def test_rejected_draft_is_reedited_and_ready_report_reused(repo, edition):
    svc = service(repo, drafts=[payload(1), payload(2)])
    report = await svc.generate_report(edition)
    assert report["status"] == "ready"
    assert svc.editor.edit.await_count == 2
    assert (await svc.generate_report(edition))["payload"] == report["payload"]
    assert svc.editor.edit.await_count == 2


@pytest.mark.asyncio
async def test_agent_draft_below_minimum_is_not_archived(repo, edition):
    svc = service(repo, drafts=[], attempts=1)
    svc.editor.research_agent = True
    svc.editor.research_and_edit = AsyncMock(
        return_value=([article(str(i)) for i in range(2)], payload(1)),
    )

    with pytest.raises(InsufficientEvidence, match="too few supported stories"):
        await svc.generate_report(edition)

    row = await repo.get(edition.report_id)
    assert row["status"] == "failed"
    assert row["payload"] is None
    svc.editor.edit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", ["shared_article", "duplicate_title", "fabricated_quote", "too_few"])
async def test_agent_draft_repaired_with_existing_evidence(repo, edition, rejection):
    draft = payload(2)
    if rejection == "shared_article":
        draft.worth_reading = [draft.top_stories.pop()]
        draft.worth_reading[0].evidence = draft.top_stories[0].evidence
        error = "the same article cannot fill multiple news slots"
    elif rejection == "duplicate_title":
        draft.top_stories[1].title = draft.top_stories[0].title
        error = "duplicate story title"
    elif rejection == "fabricated_quote":
        draft.top_stories[0].evidence[0].quote = "fabricated evidence passage"
        error = "missing or fabricated evidence quote"
    else:
        draft = payload(1)
        error = "too few supported stories: 1/2"
    svc = service(repo, drafts=[payload(2)])
    articles = [article(str(i)) for i in range(2)]
    svc.editor.research_agent = True
    svc.editor.research_and_edit = AsyncMock(return_value=(articles, draft))

    report = await svc.generate_report(edition)

    assert report["status"] == "ready"
    svc.editor.research_and_edit.assert_awaited_once_with(edition)
    svc.sources.collect.assert_not_awaited()
    svc.editor.edit.assert_awaited_once_with(edition, articles, validation_error=error)
    assert len(report["payload"]["top_stories"]) == 2


@pytest.mark.asyncio
async def test_valid_agent_draft_is_archived_without_reediting(repo, edition):
    svc = service(repo, drafts=[])
    svc.editor.research_agent = True
    svc.editor.research_and_edit = AsyncMock(
        return_value=([article(str(i)) for i in range(2)], payload(2)),
    )
    assert (await svc.generate_report(edition))["status"] == "ready"
    svc.editor.edit.assert_not_awaited()
    svc.sources.collect.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_repair_budget_includes_initial_draft_and_failure_can_retry(repo, edition):
    draft = payload(2)
    draft.top_stories[1].evidence = draft.top_stories[0].evidence
    svc = service(repo, drafts=[draft, draft], attempts=3)
    svc.editor.research_agent = True
    svc.editor.research_and_edit = AsyncMock(
        return_value=([article(str(i)) for i in range(2)], draft),
    )

    with pytest.raises(ValueError, match="the same article cannot fill multiple news slots"):
        await svc.generate_report(edition)

    assert svc.editor.edit.await_count == 2
    svc.editor.research_and_edit.assert_awaited_once()
    row = await repo.get(edition.report_id)
    assert row["status"] == "failed"
    assert row["payload"] is None
    svc.editor.research_and_edit.return_value = ([article(str(i)) for i in range(2)], payload(2))
    assert (await svc.generate_report(edition))["status"] == "ready"
    assert svc.editor.research_and_edit.await_count == 2
    assert svc.editor.edit.await_count == 2


@pytest.mark.asyncio
async def test_agent_repair_timeout_is_not_retried(repo, edition):
    svc = service(repo, drafts=[TimeoutError()])
    svc.editor.research_agent = True
    svc.editor.research_and_edit = AsyncMock(
        return_value=([article(str(i)) for i in range(2)], payload(1)),
    )
    with pytest.raises(TimeoutError):
        await svc.generate_report(edition)
    svc.editor.edit.assert_awaited_once()
    assert (await repo.get(edition.report_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_exhausted_attempts_fail_and_next_run_recollects(repo, edition):
    svc = service(repo, drafts=[payload(1), payload(1)], attempts=2)
    with pytest.raises(InsufficientEvidence):
        await svc.generate_report(edition)
    assert svc.editor.edit.await_count == 2
    assert (await repo.get(edition.report_id))["status"] == "failed"
    svc.editor.edit.side_effect = [payload(2)]
    assert (await svc.generate_report(edition))["status"] == "ready"
    assert svc.sources.collect.await_count == 2


@pytest.mark.asyncio
async def test_edit_timeout_fails_and_next_run_recollects(repo, edition):
    svc = service(repo, drafts=[TimeoutError(), payload(2)])
    with pytest.raises(TimeoutError):
        await svc.generate_report(edition)
    row = await repo.get(edition.report_id)
    assert row["status"] == "failed"
    assert row["payload"] is None
    assert (await svc.generate_report(edition))["status"] == "ready"
    assert svc.sources.collect.await_count == 2


@pytest.mark.asyncio
async def test_complete_requires_live_generation_lease(repo, edition):
    token = await repo.claim(edition)
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_reports SET lease_until=0"))
    with pytest.raises(RuntimeError, match="lease"):
        await repo.complete(edition.report_id, token, "ready", [], payload(2))


@pytest.mark.asyncio
async def test_retention_protects_active_generation_and_pending_delivery(repo, edition):
    cutoff = time.time() - 40 * 86400
    token = await repo.claim(edition)
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_reports SET updated_at=?", (cutoff,)))
    assert await repo.prune(30) == 0
    await repo.fail(edition.report_id, token, "failed")
    await repo.stage_deliveries(edition.report_id, ["1"])
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_reports SET updated_at=?", (cutoff,)))
    assert await repo.prune(30) == 0
    lease = await repo.claim_delivery(edition.report_id, "1", ttl=30)
    await repo.mark_delivery(edition.report_id, "1", "sent", token=lease)
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_reports SET updated_at=?", (cutoff,)))
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_deliveries SET updated_at=?", (cutoff,)))
    assert await repo.prune(30) == 1
    assert await repo.get(edition.report_id) is None
    assert await repo.deliveries(edition.report_id) == []


@pytest.mark.asyncio
async def test_insufficient_unique_evidence_uses_fallback(edition):
    first = SimpleNamespace(name="first", search=AsyncMock(return_value=[article("0")]))
    second = SimpleNamespace(name="second", search=AsyncMock(return_value=[article("1")]))
    cfg = NewsConfig(min_stories=2, target_stories=2, queries=("a", "b"))
    pool = SourcePool([first, second], cfg)
    assert len(await pool.collect(edition, set())) == 2
    assert second.search.await_count == 2
    first.search.return_value = [article("0"), article("1")]
    second.search.reset_mock()
    assert len(await pool.collect(edition, set())) == 2
    second.search.assert_not_awaited()


@pytest.fixture
def sender(monkeypatch):
    from core.adapters.news import delivery

    send = AsyncMock()
    message = SimpleNamespace(send=send)
    monkeypatch.setattr(delivery, "UniMessage", SimpleNamespace(text=lambda _: message))
    return send


def report():
    return {"id": "r", "scheduled_at": time.time(), "payload": payload().model_dump()}


@pytest.mark.asyncio
async def test_deliver_marks_sent_and_never_resends(repo, sender):
    from core.adapters.news.delivery import deliver

    assert await deliver(repo, report(), [1, 2], NewsConfig()) == [1, 2]
    rows = {row["target"]: (row["state"], row["attempts"]) for row in await repo.deliveries("r")}
    assert rows == {"1": ("sent", 1), "2": ("sent", 1)}
    assert await deliver(repo, report(), [1, 2], NewsConfig()) == []
    assert sender.await_count == 2


@pytest.mark.asyncio
async def test_rejected_delivery_requires_explicit_retry(repo, sender):
    from nonebot.adapters.milky.exception import ActionFailed

    from core.adapters.news.delivery import deliver

    async def reject(**kwargs):
        try:
            raise ActionFailed(status="failed", retcode=403, message="rejected")
        except ActionFailed as exc:
            raise RuntimeError("exporter failed") from exc

    sender.side_effect = reject
    assert await deliver(repo, report(), [1], NewsConfig()) == []
    row = (await repo.deliveries("r"))[0]
    assert row["state"] == "failed" and row["error"] == "RuntimeError"
    sender.side_effect = None
    assert await deliver(repo, report(), [1], NewsConfig()) == []
    assert sender.await_count == 1
    assert await repo.retry_failed("r", ["1"]) == ["1"]
    assert await deliver(repo, report(), ["1"], NewsConfig(), stage=False) == [1]
    assert (await repo.deliveries("r"))[0]["state"] == "sent"


@pytest.mark.asyncio
async def test_failed_message_preparation_can_be_requeued_without_a_send(repo, sender, monkeypatch):
    from core.adapters.news import delivery

    def fail_render(_report):
        raise TimeoutError()

    monkeypatch.setattr(delivery, "render_text", fail_render)
    assert await delivery.deliver(repo, report(), [1], NewsConfig()) == []
    sender.assert_not_awaited()
    assert await repo.retry_failed("r", ["1"]) == ["1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, ConnectionResetError, RuntimeError])
async def test_unconfirmed_send_blocks_retry_but_other_targets_continue(repo, sender, failure):
    from core.adapters.news.delivery import deliver

    sender.side_effect = [failure("unconfirmed"), None]
    assert await deliver(repo, report(), [1, 2], NewsConfig()) == [2]
    row, other = await repo.deliveries("r")
    assert (row["state"], row["error"], other["state"]) == ("unknown", failure.__name__, "sent")
    assert await repo.retry_failed("r", ["1"]) == []
    assert await deliver(repo, report(), [1, 2], NewsConfig()) == []
    assert sender.await_count == 2


@pytest.mark.asyncio
async def test_delivery_deadline_does_not_make_inflight_send_retryable(repo, sender):
    from core.adapters.news.delivery import deliver

    async def wait_for_receipt(**kwargs):
        await asyncio.Event().wait()

    sender.side_effect = wait_for_receipt
    assert await deliver(repo, report(), [1], SimpleNamespace(bot_id=None, send_timeout=0)) == []
    row = (await repo.deliveries("r"))[0]
    assert row["state"] == "unknown" and row["error"] == "TimeoutError"
    assert await repo.retry_failed("r", ["1"]) == []
    sender.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_receipt_write_failure_cannot_replay_or_mask_cancellation(repo, sender, monkeypatch, cancelled):
    from core.adapters.news.delivery import deliver

    if cancelled:
        sender.side_effect = asyncio.CancelledError()
    mark = AsyncMock(side_effect=RuntimeError("storage unavailable"))
    monkeypatch.setattr(repo, "mark_delivery", mark)
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await deliver(repo, report(), [1], NewsConfig())
    mark.assert_awaited_once()
    assert mark.await_args.args[2] == ("unknown" if cancelled else "sent")
    assert (await repo.deliveries("r"))[0]["state"] == "sending"
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_deliveries SET lease_until=0"))
    assert (await repo.deliveries("r"))[0]["state"] == "unknown"
    assert await repo.retry_failed("r", ["1"]) == []
    assert await deliver(repo, report(), [1], NewsConfig()) == []
    sender.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_inflight_send_is_not_replayed(repo, sender):
    from core.adapters.news.delivery import deliver

    sender.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await deliver(repo, report(), [1], NewsConfig())
    assert (await repo.deliveries("r"))[0]["state"] == "unknown"
    assert await deliver(repo, report(), [1], NewsConfig()) == []
    assert sender.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["absent", "sent", "pending", "failed", "unknown"])
async def test_retry_only_existing_failed_target(repo, sender, state):
    from core.adapters.news.delivery import deliver

    if state != "absent":
        await repo.stage_deliveries("r", ["1"])
        if state != "pending":
            lease = await repo.claim_delivery("r", "1", ttl=30)
            await repo.mark_delivery("r", "1", state, token=lease)
    targets = await repo.retry_failed("r", ["1"])
    sent = await deliver(repo, report(), targets, NewsConfig(), stage=False)
    assert sent == ([1] if state == "failed" else [])
    assert sender.await_count == (1 if state == "failed" else 0)
    if state == "absent":
        assert await repo.deliveries("r") == []


@pytest.mark.asyncio
async def test_rendering_uses_archived_edition_time():
    from core.adapters.news.rendering import render_html, render_text

    data = report() | {
        "scheduled_at": dt.datetime(2026, 9, 19, 1, tzinfo=dt.UTC).timestamp(),
        "evidence": [article(str(i)).model_dump() for i in range(2)],
    }
    for rendered in (render_html(data), render_text(data)):
        assert "2026-09-19" in rendered
        assert "09:00" in rendered


@pytest.mark.asyncio
async def test_insufficient_collection_reports_safe_diagnostics_without_editing(repo, edition):
    svc = service(repo, drafts=[payload(2)])
    svc.sources.collect.return_value = []
    svc.sources.stats = {"received": 8, "undated": 8, "outside_window": 0}
    svc.sources.errors = ["exa:mcp_tool_missing"]
    with pytest.raises(InsufficientEvidence, match=r"eligible=0/2.*undated=8.*exa:mcp_tool_missing"):
        await svc.generate_report(edition)
    svc.editor.edit.assert_not_awaited()
    assert (await repo.get(edition.report_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_editor_receives_configured_story_target(monkeypatch, edition):
    from core.application.news.editor import NewsEditor

    editor = NewsEditor(NewsConfig(target_stories=14), runtime=AsyncMock())
    run = AsyncMock(return_value=([], payload(2)))
    monkeypatch.setattr(editor, "_run_skill", run)
    await editor.edit(edition, [article(str(i)) for i in range(2)])
    assert editor.cfg.target_stories == 5
    assert len(run.call_args.args[1]["articles"]) == 2
    assert run.call_args.kwargs == {"research": False}


@pytest.mark.asyncio
async def test_editor_receives_validation_feedback(monkeypatch, edition):
    from core.application.news.editor import NewsEditor

    editor = NewsEditor(NewsConfig(min_stories=2, target_stories=2), runtime=AsyncMock())
    run = AsyncMock(return_value=([], payload(2)))
    monkeypatch.setattr(editor, "_run_skill", run)
    await editor.edit(
        edition, [article(str(i)) for i in range(2)],
        validation_error="the same article cannot fill multiple news slots",
    )
    data = run.call_args.args[1]
    assert data["validation_error"] == "the same article cannot fill multiple news slots"


async def test_concurrent_deliveries_claim_each_target_once(repo, sender):
    from core.adapters.news.delivery import deliver

    entered = asyncio.Event()
    release = asyncio.Event()

    async def send(**kwargs):
        entered.set()
        await release.wait()

    sender.side_effect = send
    other = NewsRepository(repo.path)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(deliver(repo, report(), [1], NewsConfig()))
        await entered.wait()
        assert await deliver(other, report(), [1], NewsConfig()) == []
        release.set()
    assert first.result() == [1] and sender.await_count == 1
    assert (await repo.deliveries("r"))[0]["attempts"] == 1


async def test_expired_delivery_cannot_be_claimed_or_overwritten(repo):
    await repo.stage_deliveries("r", ["1"])
    token = await repo.claim_delivery("r", "1", ttl=30)
    with pytest.raises(RuntimeError, match="lease"):
        await repo.mark_delivery("r", "1", "sent", token=token + "-foreign")
    await repo._run(lambda db: db.exec_driver_sql("UPDATE news_deliveries SET lease_until=0"))
    assert (await repo.deliveries("r"))[0]["state"] == "unknown"
    assert not await repo.claim_delivery("r", "1", ttl=30)
    with pytest.raises(RuntimeError, match="lease"):
        await repo.mark_delivery("r", "1", "sent", token=token)


@pytest.mark.asyncio
async def test_mobile_edition_caps_legacy_draft_before_archiving(repo, edition):
    draft = payload(6)
    draft.worth_reading = draft.top_stories[4:]
    draft.top_stories = draft.top_stories[:4]
    svc = service(repo, drafts=[draft])
    svc.cfg = NewsConfig(target_stories=14)
    svc.sources.collect.return_value = [article(str(i)) for i in range(6)]
    result = await svc.generate_report(edition)
    assert result["status"] == "ready"
    assert result["payload"]["worth_reading"] == []
    assert [story["title"] for story in result["payload"]["top_stories"]] == [
        f"story {i}" for i in range(5)
    ]


@pytest.mark.parametrize("count", [3, 5, 14])
def test_mobile_rendering_and_text_share_ranked_selection(count):
    from core.adapters.news.rendering import render_html, render_text

    assert NewsConfig().target_stories == 5
    stories = [payload(1).top_stories[0].model_dump() | {"title": f"item-{i}!"} for i in range(count)]
    data = report() | {
        "payload": {"top_stories": stories[:4], "worth_reading": stories[4:]},
        "evidence": [article("0").model_dump()],
    }
    html = render_html(data)
    assert html.count("<section>") == min(count, 5)
    assert f"共 {min(count, 5)} 条" in html
    assert "值得一看" not in html
    for rendered in (html, render_text(data)):
        assert rendered.count("item-") == min(count, 5)
        assert all(f"item-{i}!" in rendered for i in range(min(count, 5)))
