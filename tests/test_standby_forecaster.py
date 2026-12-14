"""The free tier's standby forecaster: started for a question only once a roster slot has dropped out of it.

Live 0f7556c: nemotron-3-ultra hit the 600 s soft deadline on minibench 47338 and 47341, which then
published on two of three. The standby (docs/constants.md "FREE_TIER_STANDBY_FORECASTER_MODEL") tops such a
question back up to three. The fan-out tests drive the real ``_research_and_make_predictions`` and gather
with ``_forecaster_with_soft_deadline`` stubbed, or ``_make_prediction`` stubbed where the soft deadline
itself is what is tested.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from forecasting_tools import BinaryQuestion, GeneralLlm, ReasonedPrediction

from main import TemplateForecaster
from metaculus_bot import fallback_openrouter, free_roster, llm_configs
from metaculus_bot.aggregation_strategies import AggregationStrategy
from metaculus_bot.constants import (
    FORECASTER_FREE_TIER_ENABLED_ENV,
    FREE_ROSTER_MIN_LISTED_IDS,
    FREE_TIER_FORECASTER_MODELS,
    FREE_TIER_STANDBY_FORECASTER_MODEL,
    FREE_TIER_STANDBY_SOFT_DEADLINE_S,
    FREE_TIER_STRUCTURED_SUPPORT_MODEL,
    FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
    FREE_TIER_SUPPORT_MODEL,
    FREE_TIER_SUPPORT_MODEL_FALLBACKS,
    SUPPORT_MODEL_ROUTE_ENV,
    WALL_CLOCK_STACKING_MIN_BUDGET,
)
from metaculus_bot.fallback_openrouter import FreeSupportLlm, build_free_support_llm, live_free_forecaster_slugs
from metaculus_bot.free_roster import check_free_roster
from metaculus_bot.llm_setup import prepare_llm_config

_SLOTS = ("slot/ultra:free", "slot/muse:free", "slot/vl:free")
_STANDBY = "standby/lightning:free"
_FILLER = frozenset(f"vendor{i}/model-{i}" for i in range(FREE_ROSTER_MIN_LISTED_IDS + 50))


@pytest.fixture(autouse=True)
def _fresh_swaps() -> Iterator[None]:
    free_roster.reset_free_roster_swaps()
    yield
    free_roster.reset_free_roster_swaps()


@pytest.fixture
def free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FORECASTER_FREE_TIER_ENABLED_ENV, "true")
    monkeypatch.setenv(SUPPORT_MODEL_ROUTE_ENV, "free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "personal-test-key")


def _llm(model: str) -> MagicMock:
    llm = MagicMock(spec=GeneralLlm)
    llm.model = model
    return llm


def _question() -> MagicMock:
    question = MagicMock(spec=BinaryQuestion)
    question.id_of_question = 47338
    question.page_url = "http://example.com/q"
    question.close_time = None
    return question


def _bot(*, standby: bool = True) -> TemplateForecaster:
    llms: dict[str, Any] = {
        "forecasters": [_llm(model) for model in _SLOTS],
        "summarizer": "mock_summarizer_model",
        "parser": "mock_parser_model",
        "researcher": "mock_researcher_model",
        "default": "mock_default_model",
    }
    if standby:
        llms["standby_forecaster"] = _llm(_STANDBY)
    bot = TemplateForecaster(llms=llms, min_forecasters_to_publish=1)
    bot._get_notepad = AsyncMock(return_value=MagicMock(total_research_reports_attempted=0))  # type: ignore[method-assign]
    bot.run_research = AsyncMock(return_value="research")  # type: ignore[method-assign]
    return bot


class _Roster:
    """A ``_forecaster_with_soft_deadline`` stand-in: each model answers, raises, or hangs, as scripted."""

    def __init__(self, script: dict[str, str]) -> None:
        self.script = script
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, question: Any, research: str, llm: Any, **kwargs: Any) -> ReasonedPrediction[float]:
        self.calls.append((llm.model, kwargs))
        action = self.script.get(llm.model, "answer")
        if action == "raise":
            raise RuntimeError(f"{llm.model} failed")
        if action == "timeout":
            raise TimeoutError
        if action == "hang":
            await asyncio.sleep(60)
        return ReasonedPrediction(prediction_value=0.5, reasoning=f"Model: {llm.model}\n\nok")

    def models(self) -> list[str]:
        return [model for model, _ in self.calls]


async def _fan_out(bot: TemplateForecaster, roster: _Roster) -> list[str]:
    """The models whose predictions reached the aggregation step."""
    bot._forecaster_with_soft_deadline = roster  # type: ignore[method-assign]
    seen: list[str] = []

    async def _route(*args: Any, valid_predictions: list[Any], **kwargs: Any) -> list[str]:
        seen.extend(prediction.reasoning.split("\n", 1)[0].removeprefix("Model: ") for prediction in valid_predictions)
        return seen

    import metaculus_bot.forecaster as forecaster_module

    original = forecaster_module.route_after_forecasts
    forecaster_module.route_after_forecasts = _route  # type: ignore[assignment]
    try:
        await bot._research_and_make_predictions(_question())
    finally:
        forecaster_module.route_after_forecasts = original
    return sorted(seen)


def _standby_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("FORECASTER_STANDBY:")]


class TestTheFanOut:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["raise", "timeout"])
    async def test_a_dropped_slot_is_topped_up_to_three(self, failure: str, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        roster = _Roster({_SLOTS[0]: failure})
        survivors = await _fan_out(_bot(), roster)
        assert survivors == sorted([_SLOTS[1], _SLOTS[2], _STANDBY])
        assert roster.models().count(_STANDBY) == 1
        assert _standby_lines(caplog) == [
            f"FORECASTER_STANDBY: question=47338 dropped={_SLOTS[0]} standby={_STANDBY} action=started reason=drop"
        ]

    @pytest.mark.asyncio
    async def test_the_standby_runs_under_its_own_shorter_deadline(self) -> None:
        roster = _Roster({_SLOTS[1]: "raise"})
        await _fan_out(_bot(), roster)
        (standby_kwargs,) = [kwargs for model, kwargs in roster.calls if model == _STANDBY]
        assert standby_kwargs["soft_deadline_s"] == FREE_TIER_STANDBY_SOFT_DEADLINE_S
        assert all("soft_deadline_s" not in kwargs for model, kwargs in roster.calls if model != _STANDBY)

    @pytest.mark.asyncio
    async def test_a_full_roster_never_starts_the_standby(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        roster = _Roster({})
        assert await _fan_out(_bot(), roster) == sorted(_SLOTS)
        assert _STANDBY not in roster.models()
        assert _standby_lines(caplog) == []

    @pytest.mark.asyncio
    async def test_two_drops_start_one_standby(self) -> None:
        roster = _Roster({_SLOTS[0]: "raise", _SLOTS[2]: "timeout"})
        assert await _fan_out(_bot(), roster) == sorted([_SLOTS[1], _STANDBY])
        assert roster.models().count(_STANDBY) == 1

    @pytest.mark.asyncio
    async def test_a_failed_standby_is_not_replaced(self) -> None:
        roster = _Roster({_SLOTS[0]: "raise", _STANDBY: "raise"})
        assert await _fan_out(_bot(), roster) == sorted(_SLOTS[1:])
        assert roster.models().count(_STANDBY) == 1

    @pytest.mark.asyncio
    async def test_a_paid_roster_has_no_standby(self) -> None:
        roster = _Roster({_SLOTS[0]: "raise"})
        assert await _fan_out(_bot(standby=False), roster) == sorted(_SLOTS[1:])
        assert _STANDBY not in roster.models()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("budget_s", "started"),
        [
            pytest.param(FREE_TIER_STANDBY_SOFT_DEADLINE_S + WALL_CLOCK_STACKING_MIN_BUDGET + 30, True, id="room"),
            pytest.param(FREE_TIER_STANDBY_SOFT_DEADLINE_S + WALL_CLOCK_STACKING_MIN_BUDGET - 30, False, id="no-room"),
            pytest.param(FREE_TIER_STANDBY_SOFT_DEADLINE_S + 30, False, id="no-room-for-stacking"),
        ],
    )
    async def test_the_standby_starts_only_while_the_question_can_hold_it(
        self, budget_s: float, started: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        monkeypatch.setattr("metaculus_bot.forecaster.PER_QUESTION_WALL_CLOCK_DEADLINE", budget_s)
        roster = _Roster({_SLOTS[0]: "raise"})
        survivors = await _fan_out(_bot(), roster)
        assert (_STANDBY in roster.models()) is started
        assert (_STANDBY in survivors) is started
        action = "started reason=drop" if started else "skipped reason=budget"
        assert _standby_lines(caplog) == [
            f"FORECASTER_STANDBY: question=47338 dropped={_SLOTS[0]} standby={_STANDBY} action={action}"
        ]

    @pytest.mark.asyncio
    async def test_the_standby_is_cancelled_at_the_question_wall_like_any_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bot = _bot()
        roster = _Roster({_SLOTS[0]: "raise", _STANDBY: "hang"})
        bot._forecaster_with_soft_deadline = roster  # type: ignore[method-assign]
        budget = MagicMock()
        remaining = iter([1000.0, 1000.0])
        budget.remaining_s.side_effect = lambda: next(remaining, 0.05)
        budget.elapsed_s.return_value = 0.0
        coros: list[Coroutine[Any, Any, ReasonedPrediction[Any]]] = [
            roster(None, "research", llm) for llm in bot._forecaster_llms
        ]
        valid, _errors, _group = await bot._gather_predictions_with_wall_clock(
            coros, 47338, budget, standby=lambda: roster(None, "research", bot._standby_forecaster_llm)
        )
        assert sorted(p.reasoning.split("\n", 1)[0] for p in valid) == [f"Model: {_SLOTS[1]}", f"Model: {_SLOTS[2]}"]
        assert bot._forecasters_dropped_count == 2  # the slot that raised, and the standby at the wall


class TestTheRealSoftDeadline:
    @pytest.mark.asyncio
    async def test_a_slow_slot_at_its_soft_deadline_starts_the_standby_which_has_its_own(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        monkeypatch.setattr("metaculus_bot.forecaster.FORECASTER_SOFT_DEADLINE", 0.2)
        monkeypatch.setattr("metaculus_bot.forecaster.FREE_TIER_STANDBY_SOFT_DEADLINE_S", 0.2)
        monkeypatch.setattr("metaculus_bot.forecaster.WALL_CLOCK_STACKING_MIN_BUDGET", 0)
        bot = _bot()

        async def _predict(question: Any, research: str, llm: Any, chart_b64: Any) -> ReasonedPrediction[float]:
            if llm.model in (_SLOTS[0], _STANDBY):
                await asyncio.sleep(5)
            return ReasonedPrediction(prediction_value=0.5, reasoning=f"Model: {llm.model}\n\nok")

        bot._make_prediction = _predict  # type: ignore[method-assign]
        budget = MagicMock()
        budget.remaining_s.return_value = 1000.0
        budget.elapsed_s.return_value = 0.0
        coros: list[Coroutine[Any, Any, ReasonedPrediction[Any]]] = [
            bot._forecaster_with_soft_deadline(_question(), "r", llm, qid=47338) for llm in bot._forecaster_llms
        ]  # type: ignore[arg-type]
        valid, _errors, _group = await bot._gather_predictions_with_wall_clock(
            coros,
            47338,
            budget,
            **bot._standby_kwargs(None, "r", qid=47338, chart_b64=None),  # type: ignore[arg-type]
        )
        assert len(valid) == 2
        soft = [r.getMessage() for r in caplog.records if r.getMessage().startswith("SOFT_DEADLINE:")]
        assert [line.split(" exceeded ")[0] for line in soft] == [
            f"SOFT_DEADLINE: forecaster model={_SLOTS[0]} qid=47338",
            f"SOFT_DEADLINE: forecaster model={_STANDBY} qid=47338",
        ]
        assert bot._forecasters_dropped_count == 2


class TestTheStandbysOwnDeadline:
    @pytest.mark.asyncio
    async def test_the_standby_is_held_to_its_own_deadline_not_the_slots(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Slot deadline 0.2 s, standby 2.0 s, standby answers in 0.6 s: it lands only under its own deadline."""
        monkeypatch.setattr("metaculus_bot.forecaster.FORECASTER_SOFT_DEADLINE", 0.2)
        monkeypatch.setattr("metaculus_bot.forecaster.FREE_TIER_STANDBY_SOFT_DEADLINE_S", 2.0)
        monkeypatch.setattr("metaculus_bot.forecaster.WALL_CLOCK_STACKING_MIN_BUDGET", 0)
        bot = _bot()

        async def _predict(question: Any, research: str, llm: Any, chart_b64: Any) -> ReasonedPrediction[float]:
            await asyncio.sleep({_SLOTS[0]: 5.0, _STANDBY: 0.6}.get(llm.model, 0.0))
            return ReasonedPrediction(prediction_value=0.5, reasoning=f"Model: {llm.model}\n\nok")

        bot._make_prediction = _predict  # type: ignore[method-assign]
        budget = MagicMock()
        budget.remaining_s.return_value = 1000.0
        budget.elapsed_s.return_value = 0.0
        coros: list[Coroutine[Any, Any, ReasonedPrediction[Any]]] = [
            bot._forecaster_with_soft_deadline(_question(), "r", llm, qid=47338) for llm in bot._forecaster_llms
        ]  # type: ignore[arg-type]
        valid, _errors, _group = await bot._gather_predictions_with_wall_clock(
            coros,
            47338,
            budget,
            **bot._standby_kwargs(None, "r", qid=47338, chart_b64=None),  # type: ignore[arg-type]
        )
        assert sorted(p.reasoning.split("\n", 1)[0] for p in valid) == sorted(
            f"Model: {m}" for m in (_SLOTS[1], _SLOTS[2], _STANDBY)
        )


class TestTheStandbyModel:
    def test_the_standby_is_no_slot_and_no_support_model(self) -> None:
        support = {
            FREE_TIER_SUPPORT_MODEL,
            *FREE_TIER_SUPPORT_MODEL_FALLBACKS,
            FREE_TIER_STRUCTURED_SUPPORT_MODEL,
            *FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
        }
        assert FREE_TIER_STANDBY_FORECASTER_MODEL not in {*FREE_TIER_FORECASTER_MODELS, *support}
        assert FREE_TIER_STANDBY_FORECASTER_MODEL.endswith(":free")

    def test_paid_has_no_standby(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(FORECASTER_FREE_TIER_ENABLED_ENV, raising=False)
        assert llm_configs.build_standby_forecaster_llm() is None
        assert live_free_forecaster_slugs() == frozenset()

    def test_free_builds_the_standby_as_a_slot_and_keeps_support_off_it(self, free_mode: None) -> None:
        standby = llm_configs.build_standby_forecaster_llm()
        assert standby is not None
        assert standby.model == FREE_TIER_STANDBY_FORECASTER_MODEL
        assert standby.allowed_tries == 1  # a slot's config, not a support role's
        assert FREE_TIER_STANDBY_FORECASTER_MODEL in live_free_forecaster_slugs()

    def test_a_support_role_never_stands_in_on_the_standby(
        self, free_mode: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Were lightning still a support fallback, the live-slug rule alone must keep the stand-in off it."""
        monkeypatch.setattr(
            fallback_openrouter, "FREE_TIER_SUPPORT_MODEL_FALLBACKS", (FREE_TIER_STANDBY_FORECASTER_MODEL,)
        )
        llm = build_free_support_llm("market_ranker", structured=False)
        assert isinstance(llm, FreeSupportLlm)
        assert llm.alternate_model is None

    @pytest.mark.parametrize(
        ("listed", "expected"),
        [
            pytest.param({*FREE_TIER_FORECASTER_MODELS, FREE_TIER_STANDBY_FORECASTER_MODEL}, True, id="listed"),
            pytest.param(set(FREE_TIER_FORECASTER_MODELS), False, id="delisted"),
            pytest.param(
                {*FREE_TIER_FORECASTER_MODELS[1:], FREE_TIER_STANDBY_FORECASTER_MODEL},
                False,
                id="a-slot-healed-onto-it",
            ),
        ],
    )
    def test_the_run_start_check_decides_the_standby(
        self, free_mode: None, listed: set[str], expected: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING)
        ids = _FILLER | {slug.removeprefix("openrouter/") for slug in {*listed, FREE_TIER_SUPPORT_MODEL}}
        swaps = check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: frozenset(ids))
        standby = llm_configs.build_standby_forecaster_llm()
        assert (standby is not None) is expected
        if not expected:
            assert any("No free standby forecaster this run" in r.getMessage() for r in caplog.records)
        delisted = FREE_TIER_STANDBY_FORECASTER_MODEL not in listed
        assert (
            ("forecaster_standby", FREE_TIER_STANDBY_FORECASTER_MODEL, None)
            in {(s.role, s.configured, s.replacement) for s in swaps}
        ) is delisted

    def test_the_setup_takes_the_standby_off_the_framework_llms(self) -> None:
        standby = _llm(_STANDBY)
        setup = prepare_llm_config(
            llms={
                "forecasters": [_llm(model) for model in _SLOTS],
                "standby_forecaster": standby,
                "summarizer": "s",
                "parser": "p",
                "researcher": "r",
            },
            aggregation_strategy=AggregationStrategy.MEDIAN,
            predictions_per_report=1,
        )
        assert setup.standby_forecaster_llm is standby
        assert "standby_forecaster" not in setup.normalized_llms
        assert setup.predictions_per_report == len(_SLOTS)
