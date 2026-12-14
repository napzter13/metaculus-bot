"""GDELT DOC 2.0 headlines: the zero-credit news rung (metaculus_bot/research/gdelt.py).

Offline: every response comes from ``tests/data/gdelt`` (recorded from the live API) through an
``httpx.MockTransport``; the suite's socket guard would refuse a real request anyway.
"""

from __future__ import annotations

import asyncio
import copy
import fcntl
import itertools
import json
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kira_scheduler.store import prune_work
from metaculus_bot.constants import (
    GDELT_GATE_DIR_ENV,
    GDELT_MAX_RECORDS,
    GDELT_MAX_URL_CHARS,
    GDELT_SECTION_MAX_CHARS,
    GDELT_USER_AGENT,
)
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

    def test_a_url_cannot_open_code_or_html_and_a_long_one_is_dropped(self) -> None:
        articles = copy.deepcopy(_recorded()["articles"][:2])
        articles[0]["url"] = "https://news.example/a`b<script>[x]"
        articles[1]["url"] = "https://news.example/" + "x" * GDELT_MAX_URL_CHARS
        (headline,) = gdelt.parse_articles({"articles": articles})
        assert headline.url == "https://news.example/a%60b%3Cscript%3E%5Bx%5D"
        assert not set("`<>[]()") & set(headline.url.removeprefix("https://"))

    def test_a_url_at_the_cap_is_kept(self) -> None:
        article = copy.deepcopy(_recorded()["articles"][0])
        article["url"] = "https://n.example/" + "x" * (GDELT_MAX_URL_CHARS - len("https://n.example/"))
        assert len(gdelt.parse_articles({"articles": [article]})) == 1

    def test_the_section_is_capped_at_a_whole_headline(self) -> None:
        when = datetime(2026, 12, 14, 12, tzinfo=UTC)
        headlines = [
            gdelt.Headline(
                title=f"{i} " + "word " * 58, domain=f"d{i}.example", url=f"https://d{i}.example/a", seen=when
            )
            for i in range(GDELT_MAX_RECORDS)
        ]
        text = gdelt.format_headlines(headlines, query="q", days=14)
        assert len(text) <= GDELT_SECTION_MAX_CHARS
        assert text.rstrip().endswith("(https://" + text.rstrip().rsplit("(https://", 1)[1])
        assert text.rstrip().splitlines()[-1].startswith("Source:[")
        kept = text.count("**") // 2
        assert 0 < kept < GDELT_MAX_RECORDS
        assert f"**{headlines[0].title}**" in text, "the newest headline is kept"
        one_more = gdelt.format_headlines(headlines[: kept + 1], query="q", days=14)
        assert one_more == text, "the next headline did not fit"

    def test_the_recorded_section_is_not_cut(self) -> None:
        headlines = gdelt.parse_articles(_recorded())
        text = gdelt.format_headlines(headlines, query="q", days=14)
        assert text.count("**") // 2 == len(headlines)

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
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_WALL_LEFT_S", 0.0)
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
    async def test_no_second_request_with_too_little_wall_left(self, monkeypatch, caplog) -> None:
        """A request sent with seconds left only spends a turn on a sure timeout (review of 3ed036d)."""
        sent: list[float] = []

        async def _slow_empty(request: httpx.Request) -> httpx.Response:
            sent.append(time.monotonic())
            await asyncio.sleep(0.5)
            return httpx.Response(200, text="{}")

        monkeypatch.setattr(gdelt, "_TRANSPORT", httpx.MockTransport(_slow_empty))
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 0.0)
        monkeypatch.setattr(gdelt, "GDELT_WALL_S", 1.2)
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_WALL_LEFT_S", 0.9)
        real_turn = gdelt._GATE.turn
        turns: list[float] = []

        async def counted_turn(max_wait: float) -> bool:
            turns.append(max_wait)
            return await real_turn(max_wait)

        monkeypatch.setattr(gdelt._GATE, "turn", counted_turn)
        with caplog.at_level(logging.INFO, logger="metaculus_bot.research.gdelt"):
            assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question()) == ""
        assert len(sent) == 1
        assert len(turns) == 1, "no gate turn is reserved (and denied to another question) for a request never sent"
        assert "status=empty articles=0 requests=1" in _marker(caplog)

    @pytest.mark.asyncio
    async def test_a_second_turn_that_comes_too_late_sends_nothing(self, api: _Api, monkeypatch) -> None:
        """The gate wait itself can eat the wall: the check runs again once the turn comes."""
        # Margins in seconds, not tenths, so a loaded machine (up to 2 s of stall) cannot flip the outcome.
        monkeypatch.setattr(gdelt, "GDELT_WALL_S", 3.0)
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_WALL_LEFT_S", 1.0)
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 0.0)
        api.answers = [(200, "{}"), (200, json.dumps(_recorded()))]
        real_turn = gdelt._GATE.turn
        turns: list[float] = []

        async def late_turn(max_wait: float) -> bool:
            granted = await real_turn(max_wait)
            turns.append(max_wait)
            if len(turns) == 2:
                await asyncio.sleep(2.5)  # granted inside max_wait, but it lands with under 1 s of the wall left
            return granted

        monkeypatch.setattr(gdelt._GATE, "turn", late_turn)
        assert await gdelt.gdelt_headlines(_TITLE, qid=1, question=_question()) == ""
        assert len(turns) == 2, "the second turn was taken"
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


# A child process taking GDELT turns on a shared gate dir: argv = ready file, go file, turns, spacing, max_wait.
# It prints every slot the gate RESERVED for it (an epoch): the gate computes those under the shared lock, so
# their spacing is exact whatever the machine's load, and no assertion below reads a wall-clock gap.
_CHILD = """
import asyncio, pathlib, sys, time
from metaculus_bot.research import gdelt
ready, go = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
turns, spacing, max_wait = int(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5])
gdelt.GDELT_MIN_REQUEST_SPACING_S = spacing
reserve = gdelt._GATE._reserve
def recording(budget):
    slot = reserve(budget)
    print(f"slot {slot!r}", flush=True)
    return slot
gdelt._GATE._reserve = recording
async def main():
    for _ in range(turns):
        print(f"granted {await gdelt._GATE.turn(max_wait)}", flush=True)
ready.write_text("1")
deadline = time.monotonic() + 120
while not go.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
asyncio.run(main())
"""


def _start_children(gate_dir: Path, work: Path, *argv_sets: tuple[int, float, float]) -> list[subprocess.Popen[str]]:
    env = {**os.environ, GDELT_GATE_DIR_ENV: str(gate_dir), "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
    procs = []
    for i, (turns, spacing, max_wait) in enumerate(argv_sets):
        argv = [str(work / f"ready-{i}"), str(work / "go"), str(turns), str(spacing), str(max_wait)]
        procs.append(
            subprocess.Popen(  # this interpreter and a literal program
                [sys.executable, "-c", _CHILD, *argv], env=env, stdout=subprocess.PIPE, text=True
            )
        )
    return procs


def _release_and_collect(work: Path, procs: list[subprocess.Popen[str]]) -> list[list[str]]:
    """Wait for every child to be imported and waiting, start them together, and return their lines."""
    deadline = time.monotonic() + 120
    while not all((work / f"ready-{i}").exists() for i in range(len(procs))):
        assert time.monotonic() < deadline, "children never came up"
        assert all(proc.poll() is None for proc in procs), "a child died before the start"
        time.sleep(0.05)
    (work / "go").write_text("1")
    lines = []
    for proc in procs:
        out, _ = proc.communicate(timeout=180)
        assert proc.returncode == 0
        lines.append(out.splitlines())
    return lines


class TestGateAcrossProcesses:
    """Tournament and MiniBench are separate processes that can overlap: one gate, in one dir, for both."""

    def test_two_processes_share_the_spacing(self, tmp_path: Path) -> None:
        gate, work = tmp_path / "gate", tmp_path / "work"
        gate.mkdir()
        work.mkdir()
        procs = _start_children(gate, work, (4, 0.3, 30.0), (4, 0.3, 30.0))
        a, b = _release_and_collect(work, procs)
        assert a.count("granted True") == 4
        assert b.count("granted True") == 4
        slots = sorted(float(line.split()[1]) for line in a + b if line.startswith("slot "))
        assert len(slots) == 8
        gaps = [later - earlier for earlier, later in itertools.pairwise(slots)]
        # Exact by construction under the shared lock (a float rounding apart), however loaded the machine.
        assert min(gaps) >= 0.3 - 1e-6, gaps

    def test_a_process_started_inside_anothers_cooldown_honours_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gate, work = tmp_path / "gate", tmp_path / "work"
        gate.mkdir()
        work.mkdir()
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(gate))
        asyncio.run(gdelt._GATE.rate_limited())  # this process met a 429: a 60 s cooldown
        ((*_, granted),) = _release_and_collect(work, _start_children(gate, work, (1, 0.0, 2.0)))
        assert granted == "granted False", "a fresh process must not send inside the other's cooldown"

    def test_without_a_gate_dir_nothing_is_shared(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv(GDELT_GATE_DIR_ENV, raising=False)
        asyncio.run(gdelt._GATE.rate_limited())
        assert not (tmp_path / "gdelt_gate.json").exists()


class TestGateLock:
    """Review of 5438c41: a stuck lock holder must cost one question its GDELT turn, never hang the loop."""

    @staticmethod
    def _hold_lock(gate: Path) -> int:
        fd = os.open(gate / "gdelt_gate.lock", os.O_RDWR | os.O_CREAT, 0o640)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    @pytest.mark.asyncio
    async def test_a_held_lock_skips_the_turn_inside_the_lock_wait(self, tmp_path: Path, monkeypatch, caplog) -> None:
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(gdelt, "GDELT_GATE_LOCK_WAIT_S", 0.2)
        fd = self._hold_lock(tmp_path)
        try:
            ticks = 0

            async def ticker() -> None:
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1

            beat = asyncio.create_task(ticker())
            with caplog.at_level(logging.WARNING, logger="metaculus_bot.research.gdelt"):
                assert await asyncio.wait_for(gdelt._GATE.turn(30.0), timeout=20) is False
            beat.cancel()
            assert ticks > 0, "the event loop kept running while the lock was tried"
            assert any("gate lock busy" in r.getMessage() for r in caplog.records)
        finally:
            os.close(fd)

    @pytest.mark.asyncio
    async def test_a_429_is_shared_off_the_event_loop(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(gdelt, "GDELT_GATE_LOCK_WAIT_S", 0.5)
        fd = self._hold_lock(tmp_path)
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        beat = asyncio.create_task(ticker())
        try:
            await gdelt._GATE.rate_limited()
            assert ticks > 0, "the loop kept running while the lock was tried"
        finally:
            beat.cancel()
            os.close(fd)

    @pytest.mark.asyncio
    async def test_a_429_under_a_held_lock_still_holds_this_process(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(gdelt, "GDELT_GATE_LOCK_WAIT_S", 0.1)
        fd = self._hold_lock(tmp_path)
        try:
            await gdelt._GATE.rate_limited()
        finally:
            os.close(fd)
        assert await gdelt._GATE.turn(2.0) is False, "the cooldown is still this process's own"

    @pytest.mark.asyncio
    async def test_a_used_gate_keeps_fresh_mtimes_and_pruning_skips_it(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path))
        lock = tmp_path / "gdelt_gate.lock"
        lock.write_text("")
        os.utime(lock, (1.0, 1.0))
        assert await gdelt._GATE.turn(5.0) is True
        assert lock.stat().st_mtime > time.time() - 600
        for name in ("gdelt_gate.lock", "gdelt_gate.json"):
            os.utime(tmp_path / name, (1.0, 1.0))
        stale = tmp_path / "old.log"
        stale.write_text("x")
        os.utime(stale, (1.0, 1.0))
        assert prune_work(tmp_path) == 1
        assert not stale.exists()
        assert (tmp_path / "gdelt_gate.lock").exists()
        assert (tmp_path / "gdelt_gate.json").exists()


class TestGateStamps:
    @pytest.mark.asyncio
    async def test_an_unusable_dir_still_spaces_this_process(self, tmp_path: Path, monkeypatch, caplog) -> None:
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path / "missing" / "dir"))
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 10.0)
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.research.gdelt"):
            assert await gdelt._GATE.turn(1.0) is True
            assert await gdelt._GATE.turn(1.0) is False
        assert [r.getMessage() for r in caplog.records] == [
            "GDELT gate dir unusable (FileNotFoundError); spacing this process alone"
        ]

    @pytest.mark.asyncio
    async def test_a_429_met_elsewhere_while_a_turn_sleeps_cancels_the_turn(self, tmp_path: Path, monkeypatch) -> None:
        """The slot was reserved before the other process's 429: its cooldown still wins. No real clock race:
        the other process's 429 lands inside the turn's own sleep."""
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(gdelt, "GDELT_MIN_REQUEST_SPACING_S", 3.0)
        assert await gdelt._GATE.turn(10.0) is True
        stamp = tmp_path / "gdelt_gate.json"
        slept: list[float] = []

        async def other_process_429_meanwhile(seconds: float) -> None:
            slept.append(seconds)
            stamp.write_text(json.dumps({**json.loads(stamp.read_text()), "cooldown_until": time.time() + 60}))

        monkeypatch.setattr(gdelt, "_sleep", other_process_429_meanwhile)
        assert await gdelt._GATE.turn(10.0) is False
        assert slept, "the turn had a slot to wait for"

    @pytest.mark.asyncio
    async def test_a_cooldown_in_the_stamp_file_holds_this_process(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv(GDELT_GATE_DIR_ENV, str(tmp_path))
        (tmp_path / "gdelt_gate.json").write_text(json.dumps({"cooldown_until": time.time() + 30}))
        assert await gdelt._GATE.turn(5.0) is False

    @pytest.mark.parametrize("content", ["not json", "[]", '{"next": "soon"}', '{"next": NaN}', ""])
    def test_an_odd_stamp_file_is_no_stamp(self, tmp_path: Path, content: str) -> None:
        path = tmp_path / "gdelt_gate.json"
        path.write_text(content)
        assert gdelt._read_stamps(path) == {}

    def test_a_far_future_stamp_cannot_lock_gdelt_out(self, tmp_path: Path) -> None:
        path = tmp_path / "gdelt_gate.json"
        path.write_text(json.dumps({"next": time.time() + 1e9, "cooldown_until": time.time() + 1e9}))
        stamps = gdelt._read_stamps(path)
        assert max(stamps.values()) <= time.time() + 120
