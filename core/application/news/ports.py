"""Evidence, editing and archive interfaces owned by the news workflow."""

from typing import Protocol

from core.contracts.transcript import TurnMessage

from .schemas import Article, Edition, NewsPayload


class ResearchEvidence(Protocol):
    def articles(self, messages: tuple[TurnMessage, ...], edition: Edition) -> list[Article]: ...


class NewsSource(Protocol):
    name: str

    async def search(self, query: str, edition: Edition) -> list[Article]: ...


class ArticleCollector(Protocol):
    async def collect(self, edition: Edition, seen: set[str]) -> list[Article]: ...


class Editor(Protocol):
    @property
    def research_agent(self) -> bool: ...
    async def research_and_edit(self, edition: Edition) -> tuple[list[Article], NewsPayload | None]: ...
    async def edit(
        self, edition: Edition, articles: list[Article], *, validation_error: str | None = None,
    ) -> NewsPayload: ...


class ReportArchive(Protocol):
    async def get(self, report_id: str) -> dict | None: ...
    async def claim(self, edition: Edition, ttl: int) -> str | None: ...
    async def complete(
        self, report_id: str, token: str, status: str, articles: list[Article], payload: NewsPayload,
    ) -> None: ...
    async def fail(self, report_id: str, token: str, error: str) -> None: ...
