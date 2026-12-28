"""Queue 9: the tournament run forecasts its discovered set, each question once, labels each post with its own
season, and a new season keeps the old one's hard stop from ending the run."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from forecasting_tools import MetaculusApi

from metaculus_bot import cli
from metaculus_bot.cli import RunMode, _check_tournament_dates, _run_forecasts, persisted_tournament_id
from metaculus_bot.constants import MANTIC_TOURNAMENT_ID, METACULUS_CUP_ID, TOURNAMENT_ID, TournamentExpiredError
from metaculus_bot.research.persistence import ResearchPersistenceWriter
from metaculus_bot.tournament_set import TournamentSet
from tests.cli_test_helpers import _cli_main_test_mode, _forecaster_class

_SPRING = "spring-futureeval-2027"


def _question(post_id: int, question_id: int) -> MagicMock:
    question = MagicMock()
    question.id_of_post, question.id_of_question = post_id, question_id
    return question


def _bot(open_by_tournament: dict[str, list[MagicMock]]) -> MagicMock:
    bot = MagicMock()
    bot.metaculus_client.get_all_open_questions_from_tournament.side_effect = lambda tid: open_by_tournament[tid]
    bot.forecast_questions = AsyncMock(return_value=["report"])
    bot.forecast_on_tournament = AsyncMock(return_value=["report"])
    return bot


class TestTwoSeasons:
    def test_each_question_is_forecast_once_and_labelled_with_its_first_season(self) -> None:
        shared = _question(100, 1100)
        fall = [_question(99, 1099), shared]
        spring = [_question(100, 1100), _question(200, 1200)]  # the shared post again, as a separate fetch returns it
        bot = _bot({TOURNAMENT_ID: fall, _SPRING: spring})
        labels: dict[int, str] = {}

        def label_post(post: int, tid: str) -> None:
            labels.setdefault(post, tid)

        with patch("metaculus_bot.cli.drain_litellm_callbacks", AsyncMock()):
            result = _run_forecasts(
                bot,
                "tournament",
                tournament_ids=(TOURNAMENT_ID, _SPRING),
                label_post=label_post,
            )
        assert result == ["report"]
        bot.forecast_questions.assert_awaited_once_with([fall[0], shared, spring[1]], return_exceptions=True)
        bot.forecast_on_tournament.assert_not_awaited()
        assert labels == {99: TOURNAMENT_ID, 100: TOURNAMENT_ID, 200: _SPRING}
        assert bot.skip_previously_forecasted_questions is True

    def test_subquestions_of_one_post_are_all_kept(self) -> None:
        group = [_question(300, 1301), _question(300, 1302)]
        bot = _bot({TOURNAMENT_ID: group, _SPRING: []})
        with patch("metaculus_bot.cli.drain_litellm_callbacks", AsyncMock()):
            _run_forecasts(bot, "tournament", tournament_ids=(TOURNAMENT_ID, _SPRING))
        bot.forecast_questions.assert_awaited_once_with(group, return_exceptions=True)

    def test_only_posts_filters_the_whole_set(self, caplog: pytest.LogCaptureFixture) -> None:
        bot = _bot({TOURNAMENT_ID: [_question(99, 1099)], _SPRING: [_question(200, 1200)]})
        with (
            patch("metaculus_bot.cli.drain_litellm_callbacks", AsyncMock()),
            caplog.at_level(logging.INFO, logger="metaculus_bot.cli"),
        ):
            _run_forecasts(bot, "tournament", only_posts=frozenset({200}), tournament_ids=(TOURNAMENT_ID, _SPRING))
        (forecast,) = bot.forecast_questions.await_args.args[0]
        assert forecast.id_of_post == 200
        assert "ONLY_POSTS: requested=200 matched=200 dropped=1" in caplog.messages

    def test_one_season_is_the_framework_path_untouched(self) -> None:
        bot = _bot({})
        with patch("metaculus_bot.cli.drain_litellm_callbacks", AsyncMock()):
            _run_forecasts(bot, "tournament", tournament_ids=(_SPRING,))
        bot.forecast_on_tournament.assert_awaited_once_with(_SPRING, return_exceptions=True)


class TestEveryOtherModeKeepsItsOneTournament:
    """Review of d19c2c7: the set belongs to the tournament mode alone. Any other mode, handed a set, still
    forecasts exactly its own configured id through the framework path, and never fetches a second one."""

    @pytest.mark.parametrize(
        ("run_mode", "slug"),
        [
            ("mantic", MANTIC_TOURNAMENT_ID),
            ("minibench", MetaculusApi.CURRENT_MINIBENCH_ID),
            ("metaculus_cup", METACULUS_CUP_ID),
            ("quarterly_cup", METACULUS_CUP_ID),
        ],
    )
    def test_a_set_never_leaks_into_another_mode(self, run_mode: RunMode, slug: str) -> None:
        bot = _bot({})
        with patch("metaculus_bot.cli.drain_litellm_callbacks", AsyncMock()):
            _run_forecasts(bot, run_mode, tournament_ids=(TOURNAMENT_ID, _SPRING))
        bot.forecast_on_tournament.assert_awaited_once_with(slug, return_exceptions=True)
        bot.metaculus_client.get_all_open_questions_from_tournament.assert_not_called()
        bot.forecast_questions.assert_not_awaited()

    @pytest.mark.parametrize(
        ("run_mode", "slug"),
        [("mantic", MANTIC_TOURNAMENT_ID), ("minibench", MetaculusApi.CURRENT_MINIBENCH_ID)],
    )
    def test_with_a_filter_only_its_own_tournament_is_fetched(self, run_mode: RunMode, slug: str) -> None:
        bot = _bot({slug: [_question(650, 1650)]})
        with patch("metaculus_bot.cli.drain_litellm_callbacks", AsyncMock()):
            _run_forecasts(bot, run_mode, only_posts=frozenset({650}), tournament_ids=(TOURNAMENT_ID, _SPRING))
        bot.metaculus_client.get_all_open_questions_from_tournament.assert_called_once_with(slug)


class TestTheArchiveLabel:
    def test_a_run_is_labelled_with_its_first_season(self) -> None:
        assert persisted_tournament_id("tournament", (_SPRING,)) == _SPRING
        assert persisted_tournament_id("tournament") == TOURNAMENT_ID
        assert persisted_tournament_id("test_questions", (_SPRING,)) == TOURNAMENT_ID

    def test_a_labelled_post_is_filed_under_its_own_season(self) -> None:
        writer = ResearchPersistenceWriter(
            run_mode="tournament", platform="metaculus", tournament_id=TOURNAMENT_ID, run_id="r"
        )
        writer.label_post(200, _SPRING)
        common = {
            "page_url": "u",
            "question_text": "q",
            "research_text": "r",
            "providers_used": [],
            "gap_fill_used": False,
        }
        writer.record(qid=1200, post_id=200, **common)
        writer.record(qid=1099, post_id=99, **common)
        writer.record(qid=1, post_id=None, **common)
        assert [r["tournament_id"] for r in writer._records] == [_SPRING, TOURNAMENT_ID, TOURNAMENT_ID]


class TestTheHardStopLooksAtTheSet:
    def test_a_discovered_season_turns_the_stop_into_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("metaculus_bot.cli.check_tournament_dates", side_effect=TournamentExpiredError("stale")),
            caplog.at_level(logging.WARNING, logger="metaculus_bot.cli"),
        ):
            assert _check_tournament_dates("tournament", (_SPRING,)) is False
        assert any(_SPRING in r.getMessage() and "hard stop" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("ids", [(TOURNAMENT_ID,), ()])
    def test_the_configured_season_alone_still_stops(self, ids: tuple[str, ...]) -> None:
        with (
            patch("metaculus_bot.cli.check_tournament_dates", side_effect=TournamentExpiredError("stale")),
            pytest.raises(TournamentExpiredError),
        ):
            _check_tournament_dates("tournament", ids)

    def test_main_hands_the_set_to_the_stop_and_the_forecast(self) -> None:
        forecaster_class = _forecaster_class()
        bot = forecaster_class.return_value
        bot.metaculus_client.get_all_open_questions_from_tournament.return_value = []
        found = TournamentSet(ids=(_SPRING,), source="api", reason="ok")
        with (
            _cli_main_test_mode(alertable_count=0, mode="tournament", forecaster_class=forecaster_class),
            patch("metaculus_bot.cli.resolve_tournament_set", return_value=found) as resolve,
            patch("metaculus_bot.cli.check_tournament_dates", side_effect=TournamentExpiredError("stale")),
        ):
            cli.main()
        resolve.assert_called_once_with()
        bot.forecast_on_tournament.assert_awaited_once_with(_SPRING, return_exceptions=True)

    @pytest.mark.parametrize("run_mode", ["minibench", "test_questions"])
    def test_other_modes_never_read_the_list(self, run_mode: str) -> None:
        with (
            _cli_main_test_mode(alertable_count=0, mode=run_mode),
            patch("metaculus_bot.cli.resolve_tournament_set") as resolve,
        ):
            cli.main()
        resolve.assert_not_called()
