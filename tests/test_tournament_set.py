"""Queue 9: a tournament run forecasts every open FutureEval bot season, found on Metaculus's tournaments list.

The rows below are shaped like the live list (``/api/projects/tournaments/``, read 2026-12-17): the bot seasons
carry a prize pool, ``type=tournament`` and a FutureEval name or an aib / futureeval slug; the look-alikes are
real rows too. No test reaches the network; ``fetch`` is injected.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from metaculus_bot import tournament_set
from metaculus_bot.constants import (
    FORECASTING_PERMISSIONS,
    TOURNAMENT_ID,
    TOURNAMENT_LIST_TIMEOUT_S,
    TOURNAMENT_SET_MAX,
)
from metaculus_bot.tournament_set import TournamentSet, configured_is_open, is_open_bot_season, resolve_tournament_set
from scripts.telemetry.markers import MARKER_SPECS


def _row(slug: str | None, name: str, start: str | None, end: str | None, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": abs(hash(slug)) % 100000,
        "slug": slug,
        "name": name,
        "type": "tournament",
        "prize_pool": "50000.00",
        "start_date": start,
        "forecasting_end_date": end,
        "bot_leaderboard_status": "bots_only",
        "user_permission": "forecaster",
    }
    row.update(extra)
    return row


FALL_2026 = _row(TOURNAMENT_ID, "Fall 2026 FutureEval Bot Tournament", "2026-09-28T00:00:00Z", "2027-01-06T00:00:00Z")
SPRING_2027 = _row(
    "spring-futureeval-2027", "Spring 2027 FutureEval Bot Tournament", "2027-01-04T00:00:00Z", "2027-05-06T00:00:00Z"
)
SUMMER_2026 = _row(
    "summer-futureeval-2026", "Summer 2026 FutureEval Bot Tournament", "2026-05-18T00:00:00Z", "2026-09-06T00:00:00Z"
)
AI_PATHWAYS = _row(
    "foresight-ai-pathways",
    "AI Pathways Tournament",
    "2025-08-19T00:00:00Z",
    "2031-01-01T00:00:00Z",
    prize_pool="5000.00",
    bot_leaderboard_status="exclude_and_show",
)
AI_CHIPS = _row("chinese-ai-chips", "Chinese AI Chips", "2023-12-06T00:00:00Z", "2033-01-01T00:00:00Z", prize_pool=None)
AI_2027 = _row("ai-2027", "AI 2027", "2025-06-10T00:00:00Z", "2041-01-02T00:00:00Z", type="question_series")
WARMUP = _row("ai-benchmarking-warmup", "AI benchmarking warmup", "2024-06-04T00:00:00Z", None, prize_pool=None)
LIVE_SHAPED = [FALL_2026, SUMMER_2026, AI_PATHWAYS, AI_CHIPS, AI_2027, WARMUP]

DURING_FALL = datetime(2026, 12, 17, 12, tzinfo=UTC)
OVERLAP = datetime(2027, 1, 5, 12, tzinfo=UTC)
AFTER_FALL = datetime(2027, 1, 8, 12, tzinfo=UTC)


def _resolve(rows: list[Any], now: datetime) -> TournamentSet:
    return resolve_tournament_set(now=now, fetch=lambda: rows)


class TestTheSet:
    def test_today_it_is_the_configured_season(self) -> None:
        assert _resolve(LIVE_SHAPED, DURING_FALL) == TournamentSet((TOURNAMENT_ID,), "api", "ok")

    def test_two_overlapping_seasons_are_both_forecast(self) -> None:
        """Spring 2026 opened 2026-01-05 while Fall 2025 still ran; the next spring will do the same."""
        chosen = _resolve([*LIVE_SHAPED, SPRING_2027], OVERLAP)
        assert chosen == TournamentSet((TOURNAMENT_ID, "spring-futureeval-2027"), "api", "ok")

    def test_a_new_season_runs_alone_once_the_configured_one_ended(self) -> None:
        assert _resolve([*LIVE_SHAPED, SPRING_2027], AFTER_FALL).ids == ("spring-futureeval-2027",)

    def test_a_season_published_before_it_starts_waits_for_its_start(self) -> None:
        early = {**SPRING_2027, "start_date": "2027-01-06T12:00:00Z"}
        assert _resolve([*LIVE_SHAPED, early], OVERLAP).ids == (TOURNAMENT_ID,)
        assert _resolve([*LIVE_SHAPED, early], datetime(2027, 1, 6, 12, tzinfo=UTC)).ids == (
            TOURNAMENT_ID,
            "spring-futureeval-2027",
        )

    def test_an_ended_season_is_never_in_it(self) -> None:
        assert "summer-futureeval-2026" not in _resolve(LIVE_SHAPED, DURING_FALL).ids
        assert not is_open_bot_season(SUMMER_2026, datetime(2026, 9, 6, tzinfo=UTC)), "forecasting_end is exclusive"
        assert is_open_bot_season(SUMMER_2026, datetime(2026, 9, 5, 23, 59, tzinfo=UTC))

    def test_no_open_season_falls_back_to_the_configured_id_without_alarm(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="metaculus_bot.tournament_set"):
            chosen = _resolve(LIVE_SHAPED, AFTER_FALL)
        assert chosen == TournamentSet((TOURNAMENT_ID,), "configured", "none_open")
        (record,) = [r for r in caplog.records if r.getMessage().startswith("TOURNAMENT_SET:")]
        assert record.levelno == logging.INFO

    def test_the_configured_season_is_a_floor_through_its_last_day(self) -> None:
        """The list says Fall 2026 stops at 2027-01-06 00:00; TOURNAMENT_END_DATE names 01-06 as its last day."""
        last_day = datetime(2027, 1, 6, 23, 59, tzinfo=UTC)
        assert configured_is_open(last_day)
        assert not configured_is_open(datetime(2027, 1, 7, tzinfo=UTC))
        assert _resolve(LIVE_SHAPED, last_day).ids == (TOURNAMENT_ID,)
        assert _resolve([*LIVE_SHAPED, SPRING_2027], last_day).ids == (TOURNAMENT_ID, "spring-futureeval-2027")

    def test_the_cap_keeps_the_floor_and_the_newest(self, caplog: pytest.LogCaptureFixture) -> None:
        extra = [
            _row(f"x{i}-futureeval-2027", f"X{i} FutureEval", f"2026-12-0{i}T00:00:00Z", "2027-06-01T00:00:00Z")
            for i in range(1, 5)
        ]
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.tournament_set"):
            chosen = _resolve([*LIVE_SHAPED, *extra], DURING_FALL)
        assert len(chosen.ids) == TOURNAMENT_SET_MAX == 3
        assert chosen.ids == (TOURNAMENT_ID, "x4-futureeval-2027", "x3-futureeval-2027")
        assert any("capped at 3 of 5" in r.getMessage() for r in caplog.records)


class TestTheBotMustBeAllowedToForecast:
    """Queue 10: the list row carries the token's own ``user_permission``. A season where the bot only views would
    be researched and forecast at full cost and then refused at every publish, so it is skipped, at WARNING."""

    @pytest.mark.parametrize("permission", ["viewer", None, "", "owner?"])
    def test_a_season_it_may_not_forecast_on_is_skipped(
        self, permission: str | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = {**SPRING_2027, "user_permission": permission}
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.tournament_set"):
            chosen = _resolve([*LIVE_SHAPED, viewer], OVERLAP)
        assert chosen == TournamentSet((TOURNAMENT_ID,), "api", "ok")
        assert (
            f"Tournament set skips open bot season spring-futureeval-2027: user_permission={permission} "
            "does not allow forecasting" in caplog.messages
        )

    @pytest.mark.parametrize("permission", sorted(FORECASTING_PERMISSIONS))
    def test_every_forecasting_role_is_kept(self, permission: str) -> None:
        assert {"forecaster", "curator", "admin", "creator"} == FORECASTING_PERMISSIONS
        row = {**SPRING_2027, "user_permission": permission}
        assert _resolve([*LIVE_SHAPED, row], OVERLAP).ids == (TOURNAMENT_ID, "spring-futureeval-2027")

    def test_only_open_bot_seasons_are_asked(self, caplog: pytest.LogCaptureFixture) -> None:
        """Ended seasons and look-alikes where the bot is a viewer say nothing: the skip names real candidates."""
        viewers = [{**row, "user_permission": "viewer"} for row in LIVE_SHAPED if row is not FALL_2026]
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.tournament_set"):
            _resolve([FALL_2026, *viewers], OVERLAP)
        assert not [m for m in caplog.messages if "skips" in m]

    def test_the_configured_floor_is_never_asked(self) -> None:
        # The whole verdict: a floor the check dropped would come back as the same id through the fallback.
        chosen = _resolve([{**FALL_2026, "user_permission": "viewer"}, SPRING_2027], OVERLAP)
        assert chosen == TournamentSet((TOURNAMENT_ID, "spring-futureeval-2027"), "api", "ok")

    def test_one_viewer_season_does_not_cost_the_others(self) -> None:
        other = {**SPRING_2027, "slug": "spring-aib-2027", "start_date": "2027-01-03T00:00:00Z"}
        viewer = {**SPRING_2027, "user_permission": "viewer"}
        assert _resolve([*LIVE_SHAPED, viewer, other], OVERLAP).ids == (TOURNAMENT_ID, "spring-aib-2027")


class TestWhatCountsAsABotSeason:
    @pytest.mark.parametrize(
        "row",
        [
            pytest.param(AI_PATHWAYS, id="an-ai-tournament-with-a-prize-that-excludes-bots"),
            pytest.param({**AI_PATHWAYS, "bot_leaderboard_status": "include"}, id="an-ai-tournament-named-otherwise"),
            pytest.param(AI_CHIPS, id="no-prize"),
            pytest.param(AI_2027, id="a-question-series"),
            pytest.param(WARMUP, id="the-old-warmup"),
            pytest.param({**SPRING_2027, "bot_leaderboard_status": "exclude_and_show"}, id="futureeval-but-no-bots"),
            pytest.param({**SPRING_2027, "type": "question_series"}, id="futureeval-but-not-a-tournament"),
            pytest.param({**SPRING_2027, "prize_pool": "0.00"}, id="futureeval-without-a-prize"),
            pytest.param({**SPRING_2027, "prize_pool": "lots"}, id="an-unreadable-prize"),
            pytest.param(
                _row("minibench-2027-01", "FutureEval MiniBench", "2027-01-01T00:00:00Z", "2027-02-01T00:00:00Z"),
                id="minibench",
            ),
            pytest.param({**SPRING_2027, "forecasting_end_date": None}, id="no-end-date"),
            pytest.param({**SPRING_2027, "start_date": "soon"}, id="an-unreadable-start"),
            pytest.param({**SPRING_2027, "slug": None}, id="no-slug"),
        ],
    )
    def test_not_a_bot_season(self, row: dict[str, Any]) -> None:
        assert not is_open_bot_season(row, OVERLAP)

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param(SPRING_2027, id="name-and-slug"),
            pytest.param({**SPRING_2027, "slug": "spring-2027-bots"}, id="the-name-alone"),
            pytest.param({**SPRING_2027, "name": "Spring 2027 Bot Benchmark", "slug": "spring-aib-2027"}, id="aib"),
            pytest.param({**SPRING_2027, "name": "Q1 2027", "slug": "aibq1-2027"}, id="the-old-quarterly-slug"),
            pytest.param({**SPRING_2027, "bot_leaderboard_status": "include"}, id="bots-included"),
        ],
    )
    def test_a_bot_season(self, row: dict[str, Any]) -> None:
        assert is_open_bot_season(row, OVERLAP)


class TestDiscoveryFailure:
    """Never zero tournaments: anything wrong with the list is the configured season alone, at WARNING."""

    @staticmethod
    def _raise(exc: Exception) -> Any:
        def fetch() -> list[Any]:
            raise exc

        return fetch

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(httpx.ConnectError("down"), id="network"),
            pytest.param(
                httpx.HTTPStatusError(
                    "429",
                    request=httpx.Request("GET", "https://x"),
                    response=httpx.Response(429, request=httpx.Request("GET", "https://x")),
                ),
                id="429",
            ),
            pytest.param(TypeError("tournaments list is a dict, not a list"), id="not-a-list"),
            pytest.param(ValueError("Expecting value"), id="not-json"),
        ],
    )
    def test_an_unreadable_list(self, exc: Exception, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.tournament_set"):
            chosen = resolve_tournament_set(now=OVERLAP, fetch=self._raise(exc))
        assert chosen == TournamentSet((TOURNAMENT_ID,), "configured", "unavailable")
        assert f"TOURNAMENT_SET: ids={TOURNAMENT_ID} source=configured reason=unavailable" in caplog.messages

    def test_a_list_that_hangs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(tournament_set, "TOURNAMENT_LIST_WALL_S", 0.2)
        started = time.monotonic()
        chosen = resolve_tournament_set(now=OVERLAP, fetch=lambda: time.sleep(5) or [])
        assert time.monotonic() - started < 2
        assert chosen.reason == "unavailable"

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param([], id="empty"),
            pytest.param([SPRING_2027, AI_PATHWAYS], id="without-the-configured-season"),
            pytest.param([FALL_2026, "row"], id="not-rows"),
        ],
    )
    def test_an_implausible_list(self, rows: list[Any], caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.tournament_set"):
            chosen = _resolve(rows, OVERLAP)
        assert chosen == TournamentSet((TOURNAMENT_ID,), "configured", "implausible")
        assert any(r.getMessage().startswith("TOURNAMENT_SET:") for r in caplog.records)

    def test_the_real_fetch_reads_the_tournaments_route_with_the_bots_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        def fake_get(url: str, **kwargs: Any) -> httpx.Response:
            seen["url"], seen["headers"], seen["timeout"] = url, kwargs["headers"], kwargs["timeout"]
            return httpx.Response(200, json=[FALL_2026], request=httpx.Request("GET", url))

        monkeypatch.setenv("METACULUS_TOKEN", "t" * 40)
        monkeypatch.delenv("METACULUS_API_BASE_URL", raising=False)
        monkeypatch.setattr(tournament_set.httpx, "get", fake_get)
        assert tournament_set.fetch_tournament_rows() == [FALL_2026]
        assert seen["url"] == "https://www.metaculus.com/api/projects/tournaments/"
        assert seen["headers"] == {"Authorization": "Token " + "t" * 40}
        # A list that never answers must not hold the run: the wall backstops a per-request timeout, never replaces it.
        assert seen["timeout"] == TOURNAMENT_LIST_TIMEOUT_S == 20.0

    def test_the_real_fetch_refuses_a_non_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            tournament_set.httpx,
            "get",
            lambda url, **_: httpx.Response(200, json={"results": []}, request=httpx.Request("GET", url)),
        )
        with pytest.raises(TypeError):
            tournament_set.fetch_tournament_rows()


def test_the_line_is_the_one_the_harvester_reads(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="metaculus_bot.tournament_set"):
        _resolve([*LIVE_SHAPED, SPRING_2027], OVERLAP)
    line = next(m for m in caplog.messages if m.startswith("TOURNAMENT_SET:"))
    spec = next(s for s in MARKER_SPECS if s.name == "tournament_set")
    match = spec.regex.search(line)
    assert match is not None
    assert match.group("ids") == f"{TOURNAMENT_ID},spring-futureeval-2027"
    assert (match.group("source"), match.group("reason")) == ("api", "ok")
