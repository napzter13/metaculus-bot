"""GDELT DOC 2.0 headlines: the free, keyless news rung for the zero-credit tier.

AskNews ran dry (402, wallet depleted) and every paid search rung is closed on the free tier, so for weeks
the forecasters got no news at all. GDELT's DOC API is free, needs no key and is built for programmatic
use. This module asks it for recent English-language articles about a question and renders their
titles, dates, domains and URLs in the same shape AskNews articles reach the forecasters in.

No LLM anywhere: the free support model is often rate-limited, so the query is built from the question
title by rule (``build_queries``). No page is fetched: titles and dates only.

Politeness is GDELT's own rule, not a guess: it answers 429 "Please limit requests to one every 5
seconds", so one process-wide gate spaces every request by ``GDELT_MIN_REQUEST_SPACING_S`` and, after a
429, holds every caller off for ``GDELT_RATE_LIMIT_COOLDOWN_S``. A question makes one request, two at
most (the second, broader, only when the first found nothing), inside ``GDELT_WALL_S``.

It never raises into a forecast: every failure returns ``""`` and logs one ``RESEARCH_PROVIDER`` line
(docs/telemetry_markers.md). Receipt: docs/research.md "GDELT headlines (zero-credit)".
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from forecasting_tools import MetaculusQuestion

from metaculus_bot.constants import (
    GDELT_DEFAULT_TIMESPAN_DAYS,
    GDELT_DOC_API_URL,
    GDELT_MAX_RECORDS,
    GDELT_MAX_REQUESTS_PER_QUESTION,
    GDELT_MAX_TIMESPAN_DAYS,
    GDELT_MIN_REQUEST_SPACING_S,
    GDELT_MIN_TIMESPAN_DAYS,
    GDELT_QUEUE_WAIT_S,
    GDELT_RATE_LIMIT_COOLDOWN_S,
    GDELT_REQUEST_TIMEOUT_S,
    GDELT_USER_AGENT,
    GDELT_WALL_S,
)

logger = logging.getLogger(__name__)

PROVIDER_NAME = "gdelt"

# Tests swap in an httpx.MockTransport; None is the real network.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

_STOPWORD_TEXT = """
a an the and or of to in on at by for from with without into onto over under about above below between among
will would shall should could can may might must be is are was were been being do does did have has had
what which who whom whose when where why how many much more most less least than then that this these those
it its as if any some each every other such not no nor only own same so too very just also there their
before after during until till since through within per via vs versus next first last new
yes true false question resolve resolves resolved resolution according reported report reports official
officially announce announced exceed exceeds exceeding reach reaches reached greater fewer higher lower
january february march april june july august september october november december
jan feb mar apr jun jul aug sep sept oct nov dec monday tuesday wednesday thursday friday saturday sunday
year years month months week weeks day days date dates end start
percent percentage number amount total value top
win wins won happen happens occur occurs become becomes remain remains hold holds take takes make makes
second third fourth fifth complete recent recently vicinity portal record records recorded formal formally
adopt adopts adopted sign signs signed pass passes passed result results approve approves approved likely
contiguous entire whole overall average daily weekly monthly annual annually
"""
# Words that carry no topic: question scaffolding, resolution language, calendar words and generic verbs.
_STOPWORDS = frozenset(_STOPWORD_TEXT.split())
# Two-letter names GDELT cannot search for as words; spelled out so the topic survives.
_SHORT_NAMES = {
    "US": '"United States"',
    "UK": '"United Kingdom"',
    "EU": '"European Union"',
    "UN": '"United Nations"',
    "AI": '"artificial intelligence"',
}
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-.']*[A-Za-z0-9]|[A-Za-z0-9]")
_MAX_TERMS = 4
_BROAD_TERMS = 2
_MAX_PHRASE_WORDS = 3  # a longer capitalised run is a Title Case title, not a name: its words stand alone


def _clean_token(raw: str) -> str:
    """``U.S.`` -> ``US``, ``Trump's`` -> ``Trump``, trailing punctuation off; ``""`` for a number, an
    ordinal or a figure (``2027``, ``22nd``, ``60%``): those are the question's thresholds, not its topic."""
    if re.fullmatch(r"(?:[A-Za-z]\.)+[A-Za-z]?\.?", raw):
        raw = raw.replace(".", "")
    token = re.sub(r"'s$", "", raw.strip(".'"))
    return token if token and token[0].isalpha() else ""


def _query_term(words: list[str]) -> str:
    """One GDELT search term: a quoted phrase for several words or a hyphenated one, else the bare word."""
    if len(words) == 1 and words[0] in _SHORT_NAMES:
        return _SHORT_NAMES[words[0]]
    text = " ".join(words)
    return f'"{text}"' if len(words) > 1 or "-" in text or "'" in text or "." in text else text


def _split_title(title: str) -> tuple[list[list[str]], list[str]]:
    """The title's capitalised runs (names) and its other topic words, in title order."""
    names: list[list[str]] = []
    others: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if len(run) > _MAX_PHRASE_WORDS:
            # A Title Case stretch, not a name: its words compete as plain keywords.
            others.extend(word if word in _SHORT_NAMES else word.lower() for word in run)
        elif run:
            names.append(list(run))
        run.clear()

    for token in filter(None, (_clean_token(t) for t in _TOKEN_RE.findall(title))):
        lower = token.lower()
        keep = token in _SHORT_NAMES or len(token) > 2
        if keep and token[0].isupper() and lower not in _STOPWORDS:
            run.append(token)
            continue
        flush()
        if keep and lower not in _STOPWORDS:
            others.append(lower)
    flush()
    return names, others


def _key_terms(title: str) -> list[str]:
    """The title's topic terms, most specific first: proper-noun runs (quoted), then the other words in title order.

    A capitalised run is a name ("Federal Reserve", "Donald Trump"); the first word of the title is only
    part of one when it is not scaffolding ("Will", "What"). Numbers, dates, months and words of two
    letters or fewer are dropped (GDELT refuses very short words), except the few two-letter names in
    ``_SHORT_NAMES``.
    """
    names, others = _split_title(title)
    candidates = [_query_term(words) for words in names]
    candidates += [_query_term([word]) for word in others]
    return list(dict.fromkeys(candidates))


def build_queries(title: str) -> list[str]:
    """At most two GDELT queries for a question title: the specific one, then a broader one.

    Empty when the title has no usable term (the caller then skips GDELT with ``status=no_terms``).
    """
    terms = _key_terms(title)
    if not terms:
        return []
    specific = " ".join(terms[:_MAX_TERMS])
    # Broader: the first name and the first plain keyword (the topic word, not a second name), else two terms.
    names, _ = _split_title(title)
    name_terms = {_query_term(words) for words in names}
    keyword = next((t for t in terms if t not in name_terms), None)
    pair = [terms[0], keyword] if keyword is not None and terms[0] in name_terms else terms[:_BROAD_TERMS]
    broad = " ".join(pair)
    if broad == specific:
        # One or two terms already: loosen instead, every phrase's words searched on their own.
        words = [w for term in terms[:_BROAD_TERMS] for w in term.strip('"').split()]
        broad = " ".join(_query_term([w]) for w in words if len(w) > 2 or w in _SHORT_NAMES)
    queries = [specific] if broad in (specific, "") else [specific, broad]
    return [f"{q} sourcelang:english" for q in queries[:GDELT_MAX_REQUESTS_PER_QUESTION]]


def timespan_days(question: MetaculusQuestion | None, *, now: datetime | None = None) -> int:
    """News since the question opened, clamped to [GDELT_MIN_TIMESPAN_DAYS, GDELT_MAX_TIMESPAN_DAYS].

    What moved since the question's baseline is what the forecast needs; a question opened today still
    gets a week of context, and none reaches further back than a month. No open time: the default.
    """
    opened = getattr(question, "open_time", None) if question is not None else None
    if not isinstance(opened, datetime):
        return GDELT_DEFAULT_TIMESPAN_DAYS
    current = now or datetime.now(UTC)
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=UTC)
    days = (current - opened).days
    return max(GDELT_MIN_TIMESPAN_DAYS, min(GDELT_MAX_TIMESPAN_DAYS, days))


@dataclass(frozen=True)
class Headline:
    title: str
    domain: str
    url: str
    seen: datetime
    also: tuple[str, ...] = ()  # other domains that ran the same title (syndication), newest first


def _clean_title(raw: object) -> str:
    # Headlines are untrusted text: no markdown structure of their own inside the research bundle.
    title = re.sub(r"[*#`\[\]<>]", "", str(raw or ""))
    return re.sub(r"\s+", " ", title).strip()[:300]


def _clean_url(raw: object) -> str:
    url = str(raw or "").strip()
    if not re.match(r"https?://", url) or any(c.isspace() for c in url):
        return ""
    return url.replace("(", "%28").replace(")", "%29")


def _title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def _valid_articles(payload: Any) -> list[Headline]:
    """Every article with a title, an http(s) URL, a domain and a parseable date, cleaned, newest first."""
    articles = payload.get("articles") if isinstance(payload, dict) else None
    valid: list[Headline] = []
    for article in articles or []:
        if not isinstance(article, dict):
            continue
        title = _clean_title(article.get("title"))
        url = _clean_url(article.get("url"))
        domain = re.sub(r"[^A-Za-z0-9.\-]", "", str(article.get("domain") or "")).lower()
        try:
            seen = datetime.strptime(str(article.get("seendate")), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        if title and url and domain:
            valid.append(Headline(title=title, domain=domain, url=url, seen=seen))
    valid.sort(key=lambda h: h.seen, reverse=True)
    return valid


def parse_articles(payload: Any) -> list[Headline]:
    """GDELT ``artlist`` JSON to headlines, newest first, undated ones dropped.

    Deduplicated by domain and title, as asked, and then one step further: the same title on another
    domain (an AP story run by twenty papers) folds into the first entry's ``also`` list. In the
    2026-12-14 recording that kind of syndication repeated one title across domains, spending slots of
    the 25 on one story; folding keeps how widely it ran without spending them.
    """
    headlines: dict[str, Headline] = {}
    for item in _valid_articles(payload):
        key = _title_key(item.title)
        first = headlines.get(key)
        if first is None:
            headlines[key] = item
        elif item.domain != first.domain and item.domain not in first.also:
            headlines[key] = Headline(first.title, first.domain, first.url, first.seen, (*first.also, item.domain))
    return list(headlines.values())[:GDELT_MAX_RECORDS]


def format_headlines(headlines: list[Headline], *, query: str, days: int) -> str:
    """The AskNews article shape (bold title, publish date, linked source), minus the summary GDELT lacks."""
    lines = [
        "Here are the relevant news headlines (GDELT: titles and dates only, no article text; "
        f"query `{query}`, last {days} days, newest first):",
        "",
        "## Recent Developments & Current News",
        "",
    ]
    for h in headlines:
        lines += [
            f"**{h.title}**",
            f"Publish date: {h.seen.strftime('%B %d, %Y %I:%M %p')} UTC",
            f"Source:[{h.domain}]({h.url})" + (f" (also reported by: {', '.join(h.also)})" if h.also else ""),
            "",
        ]
    return "\n".join(lines)


class _Gate:
    """Process-wide request spacing and 429 cooldown, first come first served."""

    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._next_allowed = 0.0

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def turn(self, max_wait: float) -> bool:
        """Wait for this caller's request slot; False (no wait at all) when it lies beyond ``max_wait``."""
        started = time.monotonic()
        async with self._get_lock():
            wait = self._next_allowed - time.monotonic()
            if wait > max_wait - (time.monotonic() - started):
                return False
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_allowed = time.monotonic() + GDELT_MIN_REQUEST_SPACING_S
            return True

    def rate_limited(self) -> None:
        self._next_allowed = max(self._next_allowed, time.monotonic() + GDELT_RATE_LIMIT_COOLDOWN_S)

    def reset(self) -> None:
        """Tests: forget the clock (and a lock bound to a closed event loop)."""
        self._lock = None
        self._next_allowed = 0.0


_GATE = _Gate()


class _RateLimited(Exception):
    pass


class _BadResponse(Exception):
    pass


async def _request(query: str, days: int) -> list[Headline]:
    params = {
        "query": query,
        "mode": "artlist",
        "format": "json",
        "maxrecords": str(GDELT_MAX_RECORDS),
        "timespan": f"{days}d",
        "sort": "datedesc",
    }
    async with httpx.AsyncClient(
        timeout=GDELT_REQUEST_TIMEOUT_S, headers={"User-Agent": GDELT_USER_AGENT}, transport=_TRANSPORT
    ) as client:
        response = await client.get(GDELT_DOC_API_URL, params=params)
    if response.status_code == 429:
        raise _RateLimited()
    response.raise_for_status()
    text = response.text.strip()
    if not text:
        return []
    try:
        payload = response.json()
    except ValueError as exc:
        # GDELT answers a query it refuses (a too-short word, a bad operator) with plain text and 200.
        raise _BadResponse(text[:80]) from exc
    return parse_articles(payload)


@dataclass
class _Outcome:
    status: str = "empty"
    detail: str = "none"
    requests: int = 0
    articles: int = 0
    text: str = ""


async def _search(queries: list[str], days: int, outcome: _Outcome) -> None:
    """Run the queries in order until one finds headlines; ``outcome`` is filled in place, so a caller that
    times the whole search out still reports how many requests went out."""
    deadline: float | None = None  # GDELT_WALL_S from this question's first turn at the gate
    for query in queries:
        max_wait = GDELT_QUEUE_WAIT_S if deadline is None else deadline - time.monotonic()
        if max_wait <= 0 or not await _GATE.turn(max_wait):
            if outcome.requests == 0:
                outcome.status = "backoff"
            return
        if deadline is None:
            deadline = time.monotonic() + GDELT_WALL_S
        outcome.requests += 1
        try:
            headlines = await asyncio.wait_for(_request(query, days), timeout=max(0.1, deadline - time.monotonic()))
        except _RateLimited:
            _GATE.rate_limited()
            outcome.status, outcome.detail = "rate_limited", "429"
            return
        except TimeoutError:
            outcome.status, outcome.detail = "timeout", "TimeoutError"
            return
        except _BadResponse:
            # A refused query (plain-text answer): the broader one may still be accepted.
            outcome.status, outcome.detail = "error", "refused_query"
            continue
        except httpx.HTTPError as exc:
            outcome.status, outcome.detail = "error", type(exc).__name__
            return
        if headlines:
            outcome.status, outcome.detail = "ok", "none"
            outcome.articles = len(headlines)
            outcome.text = format_headlines(headlines, query=query, days=days)
            return
        outcome.status, outcome.detail = "empty", "none"


async def gdelt_headlines(
    question_text: str, *, qid: int | None = None, question: MetaculusQuestion | None = None
) -> str:
    """The question's GDELT headline section, or ``""``; never raises (except cancellation)."""
    started = time.monotonic()
    queries = build_queries(question_text)
    days = timespan_days(question)
    outcome = _Outcome(status="no_terms")
    if queries:
        outcome = _Outcome()
        try:
            # The hard bound on everything, the wait for a turn at the gate included: the queue wait
            # (GDELT_QUEUE_WAIT_S) and the question's own wall (GDELT_WALL_S) are separate, so six
            # questions failing over at once do not starve the sixth.
            await asyncio.wait_for(_search(queries, days, outcome), timeout=GDELT_QUEUE_WAIT_S + GDELT_WALL_S)
        except TimeoutError:
            outcome.status, outcome.detail, outcome.text = "timeout", "TimeoutError", ""
        except Exception as exc:  # noqa: BLE001  # HARNESS-SCAN-EXEMPT-broad-except  # a news rung never blocks a forecast: fail soft, logged below
            outcome.status, outcome.detail, outcome.text = "error", type(exc).__name__, ""
    logger.info(
        "RESEARCH_PROVIDER: provider=%s question=%s status=%s articles=%d requests=%d days=%d latency_ms=%d detail=%s",
        PROVIDER_NAME,
        qid,
        outcome.status,
        outcome.articles,
        outcome.requests,
        days,
        int((time.monotonic() - started) * 1000),
        outcome.detail,
    )
    return outcome.text


def gdelt_provider() -> Callable[[MetaculusQuestion], Awaitable[str]]:
    """A ResearchCallable for the provider ladder (``RESEARCH_PROVIDER=gdelt``, or the free tier without AskNews)."""

    async def _fetch(question: MetaculusQuestion) -> str:
        return await gdelt_headlines(
            question.question_text, qid=getattr(question, "id_of_question", None), question=question
        )

    return _fetch
