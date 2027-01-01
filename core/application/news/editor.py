"""News research and editing through the HyperBot QQ agent runtime."""

import json

from core.contracts.runtime import AgentRuntimeRequest, PromptRuntime
from core.contracts.transcript import TurnMessage

from .config import NewsConfig
from .ports import ResearchEvidence
from .schemas import Article, Edition, NewsPayload, canonical_url, eligible, validate_evidence


def _bind_evidence(payload: NewsPayload, articles: list[Article]) -> NewsPayload:
    aliases = {}
    for article in articles:
        aliases[article.article_id] = article.article_id
        aliases[article.url] = article.article_id
        aliases[article.title.casefold()] = article.article_id

    def bind(story):
        evidence = []
        for support in story.evidence:
            raw = support.article_id.strip()
            try:
                raw = canonical_url(raw)
            except ValueError:
                raw = raw.casefold()
            evidence.append(support.model_copy(update={"article_id": aliases.get(raw, support.article_id)}))
        return story.model_copy(update={"evidence": evidence})

    return payload.model_copy(
        update={
            "top_stories": [bind(story) for story in payload.top_stories],
            "worth_reading": [bind(story) for story in payload.worth_reading],
        }
    )


class NewsEditor:
    def __init__(self, cfg: NewsConfig, *, runtime: PromptRuntime, evidence: ResearchEvidence | None = None):
        self.cfg = cfg
        self.runtime = runtime
        self.evidence = evidence

    @property
    def research_agent(self) -> bool:
        return self.evidence is not None

    async def _run_skill(self, edition: Edition, data: dict, *, research: bool) -> tuple[tuple[TurnMessage, ...], NewsPayload | None]:
        prompt = json.dumps({
            **data,
            "mode": "research" if research else "revision",
            "window": [edition.start.isoformat(), edition.scheduled_at.isoformat()],
            "target_stories": self.cfg.target_stories,
            "min_stories": self.cfg.min_stories,
        }, ensure_ascii=False)
        result = await self.runtime.prompt(AgentRuntimeRequest(
            session_id=f"daily-news:{edition.report_id}",
            workspace_key=f"daily-news-{edition.namespace}",
            user_name="Daily news",
            prompt=prompt,
            job_prompt="daily-news",
            pinned_skills=("daily-news",),
            include_messages=research,
            output_schema=NewsPayload,
            allow_local_tools=False,
            allow_native_web_search=research,
        ))
        if result.error or result.status != "success":
            raise RuntimeError("daily news Skill execution failed")
        if result.finish_reason == "content_filter":
            raise RuntimeError("daily news response was filtered")
        payload = result.structured_output
        if payload is not None and not isinstance(payload, NewsPayload):
            raise TypeError("unexpected daily news schema")
        return result.messages, payload

    async def research_and_edit(self, edition: Edition):
        if self.evidence is None:
            raise RuntimeError("agent research is disabled")
        data = {"queries": list(self.cfg.queries)}
        messages, payload = await self._run_skill(edition, data, research=True)
        articles = eligible(self.evidence.articles(messages, edition), edition)
        if not articles:
            messages, payload = await self._run_skill(edition, {
                **data, "feedback": "上一轮没有取得符合日期要求的搜索摘要。请调整搜索词和时间范围提示。",
            }, research=True)
            articles = eligible(self.evidence.articles(messages, edition), edition)
        return articles, _bind_evidence(payload, articles) if payload is not None else None

    async def edit(self, edition, articles, *, validation_error: str | None = None):
        _, payload = await self._run_skill(edition, {
            "validation_error": validation_error,
            "articles": [article.model_dump(mode="json") for article in articles],
        }, research=False)
        if payload is None:
            raise ValueError("the revised draft did not match the news schema")
        return validate_evidence(payload, articles)
