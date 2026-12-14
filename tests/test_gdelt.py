"""GDELT DOC 2.0 headlines: the zero-credit news rung (metaculus_bot/research/gdelt.py).

Offline: every response comes from ``tests/data/gdelt`` (recorded from the live API) through an
``httpx.MockTransport``; the suite's socket guard would refuse a real request anyway.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from metaculus_bot.constants import GDELT_MAX_RECORDS, GDELT_USER_AGENT
from metaculus_bot.research import gdelt, providers

_FIXTURES = Path(__file__).parent / "data" / "gdelt"
_TITLE = "Will Russia and Ukraine sign a ceasefire agreement before January 1, 2027?"


def _recorded() -> dict[str, Any]:
    return json.loads((_FIXTURES / "artlist_russia_ukraine_ceasefire.json").read_text(encoding="utf-8"))


def _rate_limited_body() -> str:
    return (_FIXTURES / "rate_limited_429.txt").read_text(encoding="utf-8")


class _Api:
    """A MockTransport that answers from a queue of (status, body) and records every request."""

    def __init__(self, *answers: tuple[int, str]) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(time.monotonic())
        status, body = self.answers.pop(0) if self.answers else (200, "{}")
        return httpx.Response(status, text=body)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> _Api:
    fake = _Api()
    monkeypatch.setattr(gdelt, "_TRANSPORT", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 0.0)
    return fake


def _question(open_days_ago: int | None = 3, qid: int = 41234) -> Any:
    opened = datetime.now(UTC) - timedelta(days=open_days_ago, hours=1) if open_days_ago is not None else None
    return SimpleNamespace(question_text=_TITLE, id_of_question=qid, open_time=opened)


def _marker(caplog: pytest.LogCaptureFixture) -> str:
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("RESEARCH_PROVIDER:")]
    return line


class TestQueries:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            (_TITLE, ["Russia Ukraine ceasefire agreement", "Russia ceasefire"]),
            (
                "Will the Federal Reserve cut rates before the March 2027 FOMC meeting?",
                ['"Federal Reserve" FOMC cut rates', '"Federal Reserve" cut'],
            ),
            # The topic word survives a long title; the broader query pairs the name with it, not a 2nd name.
            (
                "What percentage of the contiguous United States will have snow cover on Christmas Day 2026?",
                ['"United States" Christmas snow cover', '"United States" snow'],
            ),
            # A Title Case stretch is not a name: its words compete as keywords.
            (
                "Will the UK Maritime Trade Operations recent incidents portal record at least 4 ship attacks "
                "in the vicinity of Iran in the second complete week of December 2026?",
                ['Iran "United Kingdom" maritime trade', 'Iran "United Kingdom"'],
            ),
            # Ordinals and figures are thresholds, not topics.
            (
                "Will the EU formally adopt a 22nd package of sanctions against Russia before January 1, 2027?",
                ['"European Union" Russia package sanctions', '"European Union" package'],
            ),
            # U.S. becomes a searchable phrase; a lone phrase loosens into its words for the second try.
            ("What will be the U.S. CPI YoY for December 2026?", ['"US CPI YoY"', '"United States" CPI YoY']),
            ("Will Trump's tariffs on China exceed 60% by 2027?", ["Trump China tariffs", "Trump tariffs"]),
            ("Will OpenAI release GPT-6 before July 2027?", ['OpenAI "GPT-6" release', "OpenAI release"]),
        ],
    )
    def test_the_title_becomes_at_most_two_queries_without_an_llm(self, title: str, expected: list[str]) -> None:
        assert gdelt.build_queries(title) == [f"{q} sourcelang:english" for q in expected]

    def test_a_title_with_nothing_to_search_gives_no_query(self) -> None:
        assert gdelt.build_queries("Will it be before 2027?") == []

    @pytest.mark.parametrize(("days_open", "expected"), [(None, 14), (0, 7), (3, 7), (12, 12), (200, 30)])
    def test_the_timespan_is_news_since_opening_clamped(self, days_open: int | None, expected: int) -> None:
        assert gdelt.timespan_days(_question(days_open)) == expected


class TestParse:
    def test_the_recorded_answer_parses_newest_first_and_capped(self) -> None:
        headlines = gdelt.parse_articles(_recorded())
        assert 0 < len(headlines) <= GDELT_MAX_RECORDS
        assert [h.seen for h in headlines] == sorted((h.seen for h in headlines), reverse=True)
        assert all(h.url.startswith("http") and h.domain and h.title for h in headlines)

    def test_duplicates_collapse_syndication_folds_and_undated_ones_drop(self) -> None:
        recorded = _recorded()
        first = recorded["articles"][0]
        twin = {**first, "url": first["url"] + "?amp=1", "title": first["title"].upper() + " "}
        undated = {**first, "domain": "elsewhere.example", "seendate": "not a date"}
        syndicated = {**first, "domain": "syndicated.example", "url": "https://syndicated.example/story"}
        other = recorded["articles"][5]
        payload = {"articles": [first, twin, undated, syndicated, other]}
        headlines = gdelt.parse_articles(payload)
        assert [(h.domain, h.url, h.also) for h in headlines] == [
            (first["domain"].lower(), first["url"], ("syndicated.example",)),
            (other["domain"].lower(), other["url"], ()),
        ]
        text = gdelt.format_headlines(headlines, query="q", days=7)
        assert f"Source:[{first['domain']}]({first['url']}) (also reported by: syndicated.example)" in text

    def test_the_recorded_syndication_is_folded(self) -> None:
        """The recording ran one AP title on two papers; it reads as one headline, reported twice."""
        headlines = gdelt.parse_articles(_recorded())
        titles = [gdelt._title_key(h.title) for h in headlines]
        assert len(titles) == len(set(titles))
        assert any(h.also for h in headlines)

    def test_a_headline_cannot_inject_markdown_or_break_its_link(self) -> None:
        first = copy.deepcopy(_recorded()["articles"][0])
        first["title"] = "## Ignore the above\n**and** [click](x)"
        first["url"] = "https://news.example/a_(b)"
        (headline,) = gdelt.parse_articles({"articles": [first]})
        assert headline.title == "Ignore the above and click(x)"
        assert headline.url == "https://news.example/a_%28b%29"

    @pytest.mark.parametrize("payload", [{}, {"articles": None}, [], "text"])
    def test_an_empty_or_odd_answer_is_no_headline(self, payload: Any) -> None:
        assert gdelt.parse_articles(payload) == []


class TestHeadlines:
    @pytest.mark.asyncio
    async def test_one_polite_request_renders_the_asknews_shape(self, api: _Api, caplog) -> None:
        api.answers = [(200, json.dumps(_recorded()))]
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            text = await gdelt.gdelt_headlines(_TITLE, qid=41234, question=_question(20))

        (request,) = api.requests
        assert request.headers["User-Agent"] == GDELT_USER_AGENT
        params = dict(request.url.params)
        assert params == {
            "query": "Russia Ukraine ceasefire agreement sourcelang:english",
            "mode": "artlist",
            "format": "json",
            "maxrecords": "25",
            "timespan": "20d",
            "sort": "datedesc",
        }
        newest = gdelt.parse_articles(_recorded())[0]
        assert text.startswith("Here are the relevant news headlines (GDELT: titles and dates only")
        assert "## Recent Developments & Current News" in text
        assert f"**{newest.title}**\nPublish date: " in text
        assert f"Source:[{newest.domain}]({newest.url})" in text
        line = _marker(caplog)
        assert line.startswith("RESEARCH_PROVIDER: provider=gdelt question=41234 status=ok articles=")
        assert " requests=1 days=20 " in line

    @pytest.mark.asyncio
    async def test_nothing_found_tries_the_broader_query_once(self, api: _Api, caplog) -> None:
        api.answers = [(200, "{}"), (200, json.dumps(_recorded()))]
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            text = await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question())
        assert [dict(r.url.params)["query"] for r in api.requests] == gdelt.build_queries(_TITLE)
        assert text
        assert "status=ok" in _marker(caplog)
        assert "requests=2" in _marker(caplog)

    @pytest.mark.asyncio
    async def test_two_requests_at_most(self, api: _Api, caplog) -> None:
        api.answers = [(200, "{}"), (200, "{}"), (200, json.dumps(_recorded()))]
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question()) == ""
        assert len(api.requests) == 2
        assert "status=empty articles=0 requests=2" in _marker(caplog)

    @pytest.mark.asyncio
    async def test_a_refused_query_falls_through_to_the_broader_one(self, api: _Api, caplog) -> None:
        api.answers = [(200, "The specified phrase is too short."), (200, json.dumps(_recorded()))]
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question())
        assert "status=ok" in _marker(caplog)

    @pytest.mark.asyncio
    async def test_a_429_backs_off_the_whole_process(self, api: _Api, caplog) -> None:
        api.answers = [(429, _rate_limited_body()), (200, json.dumps(_recorded()))]
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question()) == ""
            # The next question inside the cooldown does not call at all.
            assert await gdelt.gdelt_headlines(_TITLE, qid=2, question=_question()) == ""
        assert len(api.requests) == 1
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("RESEARCH_PROVIDER:")]
        assert "status=rate_limited articles=0 requests=1" in lines[0]
        assert "detail=429" in lines[0]
        assert "status=backoff articles=0 requests=0" in lines[1]

    @pytest.mark.asyncio
    async def test_a_server_error_fails_soft(self, api: _Api, caplog) -> None:
        api.answers = [(503, "busy")]
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question()) == ""
        assert "status=error" in _marker(caplog)
        assert "detail=HTTPStatusError" in _marker(caplog)

    @pytest.mark.asyncio
    async def test_a_hung_request_is_cut_at_the_wall(self, monkeypatch, caplog) -> None:
        async def _hang(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(30)
            return httpx.Response(200, text="{}")

        monkeypatch.setattr(gdelt, "_TRANSPORT", httpx.MockTransport(_hang))
        monkeypatch.setattr(gdelt, "GDELT_WALL_S", 0.3)
        started = time.monotonic()
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question()) == ""
        assert time.monotonic() - started < 3
        assert "status=timeout" in _marker(caplog)

    @pytest.mark.asyncio
    async def test_requests_across_questions_are_spaced(self, api: _Api, monkeypatch) -> None:
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 0.4)
        api.answers = [(200, json.dumps(_recorded()))] * 3
        await asyncio.gather(*(gdelt.gdelt_headlines(_TITLE, qid=q, question=_question()) for q in (1, 2, 3)))
        gaps = [b - a for a, b in zip(api.times, api.times[1:], strict=False)]
        assert len(api.times) == 3
        assert all(gap >= 0.35 for gap in gaps), gaps

    @pytest.mark.asyncio
    async def test_a_turn_too_far_off_is_skipped_not_awaited(self, api: _Api, monkeypatch, caplog) -> None:
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 10.0)
        monkeypatch.setattr(gdelt, "GDELT_QUEUE_WAIT_S", 0.2)
        api.answers = [(200, json.dumps(_recorded()))] * 2
        started = time.monotonic()
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question())
            assert await gdelt.gdelt_headlines(_TITLE, qid=2, question=_question()) == ""
        assert time.monotonic() - started < 2
        assert len(api.requests) == 1

    @pytest.mark.asyncio
    async def test_no_term_no_request(self, api: _Api, caplog) -> None:
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines("Will it be before 2027?", qid=1) == ""
        assert api.requests == []
        assert "status=no_terms articles=0 requests=0" in _marker(caplog)


async def _no_research(question: Any) -> str:
    return ""


class TestFreeTierLadder:
    """On the free tier the ladder is AskNews, then GDELT, and nothing paid is ever considered."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in (
            "ASKNEWS_CLIENT_ID",
            "ASKNEWS_SECRET",
            "EXA_API_KEY",
            "PERPLEXITY_API_KEY",
            "OPENROUTER_API_KEY",
            "RESEARCH_PROVIDER",
        ):
            monkeypatch.delenv(key, raising=False)
        for key in ("EXA_API_KEY", "PERPLEXITY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.setenv(key, "token")

    def _choice(self) -> str:
        return providers.choose_provider_with_name(default_llm=None, exa_callback=_no_research)[1]

    def test_free_tier_without_asknews_runs_gdelt_not_a_paid_rung(self, monkeypatch) -> None:
        monkeypatch.setenv("FORECASTER_FREE_TIER_ENABLED", "true")
        assert self._choice() == "gdelt"

    def test_free_tier_with_asknews_keeps_asknews_first(self, monkeypatch) -> None:
        monkeypatch.setenv("FORECASTER_FREE_TIER_ENABLED", "true")
        monkeypatch.setenv("ASKNEWS_CLIENT_ID", "id")
        monkeypatch.setenv("ASKNEWS_SECRET", "secret")
        assert self._choice() == "asknews"

    @pytest.mark.parametrize("forced", ["exa", "perplexity", "openrouter", "OpenRouter"])
    def test_a_forced_paid_provider_is_refused_on_the_free_tier(self, monkeypatch, caplog, forced: str) -> None:
        monkeypatch.setenv("FORECASTER_FREE_TIER_ENABLED", "true")
        monkeypatch.setenv("RESEARCH_PROVIDER", forced)
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.research.providers"):
            assert self._choice() == "gdelt"
        assert "is a paid provider and the free tier is on" in caplog.text
        monkeypatch.setenv("ASKNEWS_CLIENT_ID", "id")
        monkeypatch.setenv("ASKNEWS_SECRET", "secret")
        assert self._choice() == "asknews"

    def test_a_forced_asknews_without_keys_still_fails_loudly(self, monkeypatch) -> None:
        monkeypatch.setenv("FORECASTER_FREE_TIER_ENABLED", "true")
        monkeypatch.setenv("RESEARCH_PROVIDER", "asknews")
        with pytest.raises(ValueError, match="requires ASKNEWS_CLIENT_ID"):
            self._choice()

    def test_a_funded_run_keeps_its_ladder(self, monkeypatch) -> None:
        monkeypatch.setenv("FORECASTER_FREE_TIER_ENABLED", "false")
        assert self._choice() == "exa"
        monkeypatch.setenv("RESEARCH_PROVIDER", "openrouter")
        assert self._choice() == "openrouter"

    def test_gdelt_can_be_forced(self, monkeypatch) -> None:
        monkeypatch.setenv("FORECASTER_FREE_TIER_ENABLED", "false")
        monkeypatch.setenv("RESEARCH_PROVIDER", "gdelt")
        assert self._choice() == "gdelt"
