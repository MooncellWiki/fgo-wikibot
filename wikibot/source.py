"""页面来源：MediaWiki API 与本地缓存。"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterable
from typing import TYPE_CHECKING, Self

from wikibot.models import Page, PageRef

if TYPE_CHECKING:
    from wikibot.cache import PageCache
    from wikibot.config import Config, TargetConfig
    from wikibot.wiki import Wiki


class PageSource(ABC):
    """按目标集合列举 / 读取页面。"""

    name: str

    @abstractmethod
    def iter_refs(self, target: "TargetConfig") -> AsyncIterator[PageRef]:
        """只要标题，用于统计与列表。"""

    @abstractmethod
    def iter_pages(self, target: "TargetConfig") -> AsyncIterator[Page]:
        """连正文一起产出。"""

    @abstractmethod
    def fetch_pages(self, titles: Iterable[str]) -> AsyncIterator[Page]:
        """按标题精确读取。"""

    async def aclose(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()


class ApiSource(PageSource):
    """走 MediaWiki API 读取 fgo.wiki。"""

    name = "api"

    def __init__(self, wiki: "Wiki", config: "Config") -> None:
        self.wiki = wiki
        self.config = config

    async def iter_refs(self, target: "TargetConfig") -> AsyncIterator[PageRef]:
        if target.category:
            allowed_ns = set(target.namespaces)
            async for ref in self.wiki.iter_categorymembers(target.category):
                if ref.ns in allowed_ns and target.matches(ref.title):
                    yield ref
            return
        for ns in target.namespaces:
            async for ref in self.wiki.iter_allpages(ns):
                if target.matches(ref.title):
                    yield ref

    async def iter_pages(self, target: "TargetConfig") -> AsyncIterator[Page]:
        titles = [ref.title async for ref in self.iter_refs(target)]
        async for page in self.wiki.fetch_pages(titles):
            yield page

    async def fetch_pages(self, titles: Iterable[str]) -> AsyncIterator[Page]:
        async for page in self.wiki.fetch_pages(titles):
            yield page

    async def aclose(self) -> None:
        await self.wiki.aclose()


class CacheSource(PageSource):
    """从本地 ``cache/`` 读取已抓取的页面快照，支持完全离线 scan / plan。"""

    name = "cache"

    def __init__(self, cache: "PageCache") -> None:
        self.cache = cache

    async def iter_refs(self, target: "TargetConfig") -> AsyncIterator[PageRef]:
        for page in self.cache.iter_pages(namespaces=target.namespaces):
            if target.matches(page.title):
                yield page.ref

    async def iter_pages(self, target: "TargetConfig") -> AsyncIterator[Page]:
        for page in self.cache.iter_pages(namespaces=target.namespaces):
            if target.matches(page.title):
                yield page

    async def fetch_pages(self, titles: Iterable[str]) -> AsyncIterator[Page]:
        for title in titles:
            page = self.cache.load(title)
            if page is not None:
                yield page
            else:
                yield Page(title=title, missing=True)
