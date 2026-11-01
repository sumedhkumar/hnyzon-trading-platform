"""News ingestion (FR-M1-05): Finnhub if a key is set, else RSS; dedupe, max age, cap, sanitise.

Every headline is ATTACKER-CONTROLLED text. It is sanitised (app.data.sanitizer) before it is stored
in a NewsItem, so ``NewsItem.sanitized`` is True for everything this module returns, and sentiment is
computed on the sanitised text. Pattern studied (re-implemented): QuantDinger
backend_api_python/app/data_providers/news.py and tradingagents dataflows (yfinance_news, look-ahead
date filtering).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable
from urllib.parse import quote_plus

import defusedxml.ElementTree as SafeET
import httpx
import yaml
from defusedxml.common import DefusedXmlException
from pydantic import SecretStr

from app.core.enums import MarketType
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.models import NewsBundle, NewsItem
from app.data.errors import DataError, ProviderUnavailableError
from app.data.http import make_client, raise_for_status
from app.data.providers.base import LIVE_TICK_TOLERANCE, resolve_as_of
from app.data.resilience import ResilientCall
from app.data.sanitizer import sanitize_untrusted
from app.data.sentiment import LexiconScorer, SentimentScorer, aggregate

DEFAULT_FEEDS = Path(__file__).parent / "data" / "news_feeds.yaml"
HEADLINE_MAX_LEN = 300
_DASHES = "-|" + chr(0x2013) + chr(0x2014)  # hyphen, pipe, en dash, em dash (publisher separators)
_SOURCE_SUFFIX = re.compile(rf"\s+[{_DASHES}]\s+[^{_DASHES}]{{2,40}}$")
_NON_WORD = re.compile(r"[^a-z0-9 ]+")


@dataclass(frozen=True)
class RawHeadline:
    title: str
    source: str
    published_at: datetime
    url: str | None = None
    summary: str = ""


@runtime_checkable
class NewsProvider(Protocol):
    name: str

    async def fetch(
        self,
        instrument: str,
        *,
        as_of: datetime | None = None,
        max_age: timedelta = timedelta(hours=24),
        limit: int = 20,
    ) -> NewsBundle: ...


def normalize_title(title: str) -> str:
    """Key for duplicate detection: lower-case, publisher suffix and punctuation removed."""
    base = _SOURCE_SUFFIX.sub("", title.strip()).lower()
    return " ".join(_NON_WORD.sub(" ", base).split())


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def dedupe(items: Sequence[RawHeadline], similarity: float = 0.7) -> list[RawHeadline]:
    """Drop exact and near-duplicate headlines, keeping the earliest report of each story."""
    kept: list[tuple[RawHeadline, set[str]]] = []
    for item in sorted(items, key=lambda i: i.published_at):
        tokens = set(normalize_title(item.title).split())
        if not tokens:
            continue
        if any(_jaccard(tokens, seen) >= similarity for _, seen in kept):
            continue
        kept.append((item, tokens))
    return [i for i, _ in kept]


async def build_bundle(
    raw: Sequence[RawHeadline],
    *,
    source: str,
    now: datetime,
    max_age: timedelta,
    limit: int,
    scorer: SentimentScorer | None = None,
    failed_sources: tuple[str, ...] = (),
    stale: bool = False,
) -> NewsBundle:
    """Pure core: point-in-time filter -> max age -> dedupe -> newest-first cap -> sanitise -> score."""
    fresh = [r for r in raw if r.published_at <= now and now - r.published_at <= max_age]
    chosen = sorted(dedupe(fresh), key=lambda r: r.published_at, reverse=True)[:limit]
    cleaned = [
        sanitize_untrusted(r.title, source=f"news:{r.source}", max_len=HEADLINE_MAX_LEN)
        for r in chosen
    ]
    scores: list[Decimal | None] = [None] * len(chosen)
    if scorer is not None and cleaned:
        scores = list(await scorer.score_many([c.content for c in cleaned]))
    items = tuple(
        NewsItem(
            headline=c.content,
            source=r.source,
            published_at=r.published_at,
            url=r.url,
            sentiment=s,
            sanitized=True,
        )
        for r, c, s in zip(chosen, cleaned, scores, strict=True)
    )
    return NewsBundle(
        items=items,
        generated_at=now,
        source=source,
        stale=stale,
        aggregate_sentiment=aggregate([s for s in scores if s is not None]),
        failed_sources=failed_sources,
    )


def _keywords(master: InstrumentMaster, instrument: str) -> tuple[str, str, tuple[str, ...]]:
    canonical = master.normalize(instrument)
    meta = master.meta(canonical)
    return canonical, meta.market_type.value, meta.news_keywords


def _matches(text: str, keywords: Sequence[str]) -> bool:
    low = text.lower()
    return any(k.lower() in low for k in keywords)


# ---------------------------------------------------------------------------------------------
class StaticNewsProvider:
    """Serves a fixed headline list with point-in-time filtering: tests and backtest replay."""

    name = "static_news"

    def __init__(
        self,
        clock: Clock,
        headlines: Sequence[RawHeadline],
        *,
        master: InstrumentMaster | None = None,
        scorer: SentimentScorer | None = None,
    ) -> None:
        self._clock = clock
        self._headlines = list(headlines)
        self._master = master or InstrumentMaster.from_yaml()
        self._scorer = scorer

    async def fetch(
        self,
        instrument: str,
        *,
        as_of: datetime | None = None,
        max_age: timedelta = timedelta(hours=24),
        limit: int = 20,
    ) -> NewsBundle:
        now = resolve_as_of(self._clock, as_of)
        _, _, kw = _keywords(self._master, instrument)
        relevant = [h for h in self._headlines if _matches(h.title + " " + h.summary, kw)]
        return await build_bundle(
            relevant, source=self.name, now=now, max_age=max_age, limit=limit, scorer=self._scorer
        )


def _require_live(clock: Clock, as_of: datetime | None, provider: str) -> datetime:
    if as_of is not None and as_of < clock.now() - LIVE_TICK_TOLERANCE:
        raise DataError(
            f"{provider} serves live news only; use StaticNewsProvider for replay",
            missing_input="historical_news",
        )
    return resolve_as_of(clock, as_of)


# ---------------------------------------------------------------------------------------------
class FinnhubNews:
    """Finnhub /news (general | forex | crypto). Key goes in a header, never in the URL/logs."""

    name = "finnhub"
    _CATEGORY: ClassVar[dict[MarketType, str]] = {
        MarketType.FOREX: "forex",
        MarketType.CRYPTO_PERP: "crypto",
        MarketType.CRYPTO_SPOT: "crypto",
    }

    def __init__(
        self,
        clock: Clock,
        api_key: SecretStr,
        *,
        master: InstrumentMaster | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resilient: ResilientCall | None = None,
        scorer: SentimentScorer | None = None,
        base_url: str = "https://finnhub.io/api/v1",
    ) -> None:
        self._clock = clock
        self._key = api_key
        self._master = master or InstrumentMaster.from_yaml()
        self._client = make_client(base_url=base_url, transport=transport)
        self._rc = resilient or ResilientCall(self.name, clock)
        self._scorer = scorer
        self.last_stale = False

    async def fetch(
        self,
        instrument: str,
        *,
        as_of: datetime | None = None,
        max_age: timedelta = timedelta(hours=24),
        limit: int = 20,
    ) -> NewsBundle:
        now = _require_live(self._clock, as_of, self.name)
        canonical, market, kw = _keywords(self._master, instrument)
        category = self._CATEGORY.get(MarketType(market), "general")

        async def fetch_rows() -> list[dict[str, Any]]:
            response = await self._client.get(
                "/news",
                params={"category": category},
                headers={"X-Finnhub-Token": self._key.get_secret_value()},
            )
            raise_for_status(response, what="finnhub news")
            body = response.json()
            if not isinstance(body, list):
                raise DataError("finnhub: unexpected news payload", missing_input="finnhub_news")
            return body

        fetched = await self._rc.call(f"news:{category}", fetch_rows, ttl=120.0)
        self.last_stale = fetched.stale
        raw = [
            RawHeadline(
                title=str(r.get("headline", "")),
                source=str(r.get("source", "finnhub")),
                published_at=datetime.fromtimestamp(int(r["datetime"]), UTC),
                url=r.get("url"),
                summary=str(r.get("summary", "")),
            )
            for r in fetched.value
            if "datetime" in r and _matches(f"{r.get('headline', '')} {r.get('summary', '')}", kw)
        ]
        _ = canonical
        return await build_bundle(
            raw, source=self.name, now=now, max_age=max_age, limit=limit, scorer=self._scorer,
            stale=fetched.stale,
        )  # fmt: skip

    async def aclose(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class FeedSpec:
    name: str
    url: str
    market: str  # all | NSE | crypto | forex | context (News tab only, never used for an instrument)
    filter: bool
    topic: str = ""  # gold | fx | macro | india: set => the feed also feeds the News tab (unfiltered)

    def applies(self, canonical: str, market_type: MarketType) -> bool:
        if self.market == "all":
            return True
        if self.market == "NSE":
            return canonical.startswith("NSE:")
        if self.market == "crypto":
            return market_type in (MarketType.CRYPTO_PERP, MarketType.CRYPTO_SPOT)
        return market_type is MarketType.FOREX if self.market == "forex" else False


def load_feeds(path: Path = DEFAULT_FEEDS) -> list[FeedSpec]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [
        FeedSpec(f["name"], f["url"], f["market"], bool(f["filter"]), str(f.get("topic", "")))
        for f in data["feeds"]
    ]


def parse_rss(xml_text: str, source: str) -> list[RawHeadline]:
    """RSS 2.0 and Atom, parsed with defusedxml (no entity expansion / external entities)."""
    try:
        root = SafeET.fromstring(xml_text)
    except (DefusedXmlException, SafeET.ParseError) as exc:
        raise DataError(f"rss {source}: unsafe or invalid XML ({type(exc).__name__})",
                        missing_input=f"rss:{source}") from exc  # fmt: skip
    out: list[RawHeadline] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        date_text = item.findtext("pubDate")
        if not title or not date_text:
            continue
        try:
            published = parsedate_to_datetime(date_text)
        except (TypeError, ValueError):
            continue
        if published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        pub_source = (item.findtext("source") or source).strip()
        out.append(RawHeadline(title, pub_source, published.astimezone(UTC),
                               (item.findtext("link") or None), (item.findtext("description") or "")))  # fmt: skip
    ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.iter(f"{ns}entry"):
        title = (entry.findtext(f"{ns}title") or "").strip()
        date_text = entry.findtext(f"{ns}updated") or entry.findtext(f"{ns}published")
        if not title or not date_text:
            continue
        try:
            published = datetime.fromisoformat(date_text.replace("Z", "+00:00"))
        except ValueError:
            continue
        link = entry.find(f"{ns}link")
        out.append(RawHeadline(title, source, published.astimezone(UTC),
                               link.get("href") if link is not None else None))  # fmt: skip
    return out


class RssNews:
    name = "rss"

    def __init__(
        self,
        clock: Clock,
        *,
        feeds: Sequence[FeedSpec] | None = None,
        master: InstrumentMaster | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resilient: dict[str, ResilientCall] | None = None,
        scorer: SentimentScorer | None = None,
    ) -> None:
        self._clock = clock
        self._feeds = list(feeds) if feeds is not None else load_feeds()
        self._master = master or InstrumentMaster.from_yaml()
        self._client = make_client(transport=transport)
        self._rcs = resilient or {}
        self._scorer = scorer
        self.last_stale = False

    def _rc(self, feed: FeedSpec) -> ResilientCall:
        if feed.name not in self._rcs:
            self._rcs[feed.name] = ResilientCall(f"rss:{feed.name}", self._clock)
        return self._rcs[feed.name]

    async def _one(
        self, feed: FeedSpec, keywords: Sequence[str]
    ) -> tuple[FeedSpec, list[RawHeadline], bool]:
        query = quote_plus(" OR ".join(f'"{k}"' for k in keywords))
        url = feed.url.format(query=query)

        async def fetch_text() -> str:
            response = await self._client.get(url)
            raise_for_status(response, what=f"rss {feed.name}")
            parse_rss(response.text, feed.name)  # validate BEFORE it can be cached
            return response.text

        fetched = await self._rc(feed).call(f"feed:{url}", fetch_text, ttl=180.0)
        rows = parse_rss(fetched.value, feed.name)
        if feed.filter:
            rows = [r for r in rows if _matches(r.title, keywords)]
        return feed, rows, fetched.stale

    async def _plain(self, feed: FeedSpec) -> tuple[FeedSpec, list[RawHeadline], bool]:
        """One feed as published: no instrument query, no keyword filter (the News tab shows the whole market)."""

        async def fetch_text() -> str:
            response = await self._client.get(feed.url)
            raise_for_status(response, what=f"rss {feed.name}")
            parse_rss(response.text, feed.name)  # validate BEFORE it can be cached
            return response.text

        fetched = await self._rc(feed).call(f"feed:{feed.url}", fetch_text, ttl=180.0)
        return feed, parse_rss(fetched.value, feed.name), fetched.stale

    async def context(
        self,
    ) -> tuple[list[tuple[FeedSpec, RawHeadline]], tuple[str, ...], bool, int]:
        """Headlines of every topic feed: (feed, headline) rows, failed feed names, any-stale, feeds tried."""
        feeds = [f for f in self._feeds if f.topic]
        results = await asyncio.gather(*(self._plain(f) for f in feeds), return_exceptions=True)
        rows: list[tuple[FeedSpec, RawHeadline]] = []
        failed: list[str] = []
        stale = False
        for feed, res in zip(feeds, results, strict=True):
            if isinstance(res, BaseException):
                failed.append(feed.name)
                continue
            rows.extend((feed, r) for r in res[1])
            stale = stale or res[2]
        return rows, tuple(failed), stale, len(feeds)

    async def fetch(
        self,
        instrument: str,
        *,
        as_of: datetime | None = None,
        max_age: timedelta = timedelta(hours=24),
        limit: int = 20,
    ) -> NewsBundle:
        now = _require_live(self._clock, as_of, self.name)
        canonical, market, keywords = _keywords(self._master, instrument)
        feeds = [f for f in self._feeds if f.applies(canonical, MarketType(market))]
        if not feeds:
            raise ProviderUnavailableError(
                f"no RSS feeds apply to {canonical}", missing_input="news_feeds"
            )
        results = await asyncio.gather(
            *(self._one(f, keywords) for f in feeds), return_exceptions=True
        )
        raw: list[RawHeadline] = []
        failed: list[str] = []
        stale = False
        for feed, res in zip(feeds, results, strict=True):
            if isinstance(res, BaseException):
                failed.append(feed.name)
                continue
            raw.extend(res[1])
            stale = stale or res[2]
        if len(failed) == len(feeds):
            raise ProviderUnavailableError(
                f"all RSS feeds failed for {canonical}: {', '.join(failed)}", missing_input="news"
            )
        self.last_stale = stale
        return await build_bundle(
            raw, source=self.name, now=now, max_age=max_age, limit=limit, scorer=self._scorer,
            failed_sources=tuple(failed), stale=stale,
        )  # fmt: skip

    async def aclose(self) -> None:
        await self._client.aclose()


def default_news_provider(
    clock: Clock,
    *,
    finnhub_key: SecretStr | None,
    scorer: SentimentScorer | None = None,
    master: InstrumentMaster | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    feeds: Sequence[FeedSpec] | None = None,
) -> NewsProvider:
    """Finnhub when a key is configured, otherwise RSS (FR-M1-05)."""
    scorer = scorer or LexiconScorer()
    if finnhub_key is not None and finnhub_key.get_secret_value():
        return FinnhubNews(clock, finnhub_key, master=master, transport=transport, scorer=scorer)
    return RssNews(clock, feeds=feeds, master=master, transport=transport, scorer=scorer)


def digest(item: NewsItem) -> str:
    """Stable short id for citing a headline in prompts and the journal."""
    return hashlib.sha256(
        f"{item.source}|{item.published_at.isoformat()}|{item.headline}".encode()
    ).hexdigest()[:8]
