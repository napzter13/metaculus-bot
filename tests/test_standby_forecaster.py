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
import time
from collections.abc import Coroutine, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from forecasting_tools import BinaryQuestion, GeneralLlm, ReasonedPrediction

from kira_scheduler import store
from main import TemplateForecaster
from metaculus_bot import free_roster, llm_configs, stacking_route
from metaculus_bot.aggregation_strategies import AggregationStrategy
from metaculus_bot.constants import (
    FORECASTER_FREE_TIER_ENABLED_ENV,
    FORECASTER_SOFT_DEADLINE,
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
from metaculus_bot.fallback_openrouter import (
    FREE_ROUTABLE_SUPPORT_ROLES,
    FreeSupportLlm,
    build_free_support_llm,
    live_free_forecaster_slugs,
)
from metaculus_bot.free_roster import check_free_roster
from metaculus_bot.llm_setup import prepare_llm_config
from metaculus_bot.time_budget import QuestionTimeBudget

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


def _survivor_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("FORECASTERS_SURVIVED:")]


class TestSlotHealthStaysVisible:
    """Queue 6: the survivor and wall-clock lines count the configured slots; a standby is reported apart."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("script", "survived", "standby"),
        [
            pytest.param({_SLOTS[0]: "raise"}, "2/3", " standby=1", id="standby-answered"),
            pytest.param({_SLOTS[0]: "raise", _STANDBY: "raise"}, "2/3", " standby=0", id="standby-failed"),
            pytest.param({_SLOTS[0]: "raise", _SLOTS[1]: "timeout"}, "1/3", " standby=1", id="two-drops"),
            pytest.param({}, "3/3", "", id="no-drop-no-field"),
        ],
    )
    async def test_the_survivor_line(
        self, script: dict[str, str], survived: str, standby: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        await _fan_out(_bot(), _Roster(script))
        (line,) = _survivor_lines(caplog)
        assert line.startswith(f"FORECASTERS_SURVIVED: question=47338 survived={survived} models=")
        assert line.endswith(standby) if standby else "standby=" not in line

    @pytest.mark.asyncio
    async def test_an_unpublished_question_counts_slots_apart_too(self, caplog: pytest.LogCaptureFixture) -> None:
        """The scheduler reads the "Only k/n" line as survival as well: three dead slots and a live standby are 0/3."""
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        bot = _bot()
        bot.min_forecasters_to_publish = 2
        with pytest.raises(Exception, match="Only 0/3 forecasters succeeded"):
            await _fan_out(bot, _Roster(dict.fromkeys(_SLOTS, "raise")))
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["Only 0/3 forecasters succeeded for Q 47338 standby=1 (need >= 2); skipping publication."]
        assert store._UNPUBLISHED_RE.search(errors[0])[1] == "0"  # type: ignore[index]
        assert 47338 not in bot._standby_started_for

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("dead", "minimum", "survived"),
        [pytest.param(_SLOTS, 1, "0/3", id="standby-alone"), pytest.param(_SLOTS[:2], 2, "1/3", id="one-slot-and-it")],
    )
    async def test_the_standbys_answer_counts_toward_publishing(
        self, dead: Any, minimum: int, survived: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The lines count slots, the publish guard counts forecasts: a standby that reaches the minimum publishes."""
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        bot = _bot()
        bot.min_forecasters_to_publish = minimum
        published = await _fan_out(bot, _Roster(dict.fromkeys(dead, "raise")))
        assert published == sorted([*(slot for slot in _SLOTS if slot not in dead), _STANDBY])
        (line,) = _survivor_lines(caplog)
        assert f" survived={survived} " in line
        assert line.endswith(" standby=1")

    @pytest.mark.asyncio
    async def test_a_stale_start_mark_from_an_earlier_attempt_is_cleared(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An attempt that raised before its survivor line left its mark; the next fan-out starts clean."""
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        bot = _bot()
        bot._standby_started_for.add(47338)
        await _fan_out(bot, _Roster({}))
        (line,) = _survivor_lines(caplog)
        assert "standby=" not in line

    @pytest.mark.asyncio
    async def test_a_paid_roster_never_reports_a_standby(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        await _fan_out(_bot(standby=False), _Roster({_SLOTS[0]: "raise"}))
        (line,) = _survivor_lines(caplog)
        assert "survived=2/3" in line
        assert "standby=" not in line

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("script", "expected"),
        [
            pytest.param(
                {_SLOTS[0]: "raise", _STANDBY: "hang"},
                "forecasters_completed=3/3 cancelled=0",
                id="standby-cancelled",
            ),
            pytest.param(
                {_SLOTS[0]: "raise", _SLOTS[1]: "hang"},
                "forecasters_completed=2/3 cancelled=1",
                id="slot-cancelled-standby-completed",
            ),
        ],
    )
    async def test_the_wallclock_line_keeps_slot_denominators(
        self, script: dict[str, str], expected: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger="metaculus_bot.forecaster")
        bot = _bot()
        roster = _Roster(script)
        budget = MagicMock(close_limited=False)
        # The first wait and the standby's start see room; every later wait hits the wall at once.
        remaining = iter([1000.0, 1000.0])
        budget.remaining_s.side_effect = lambda: next(remaining, 0.05)
        budget.elapsed_s.return_value = 0.0
        coros: list[Coroutine[Any, Any, ReasonedPrediction[Any]]] = [
            roster(None, "research", llm) for llm in bot._forecaster_llms
        ]
        await bot._gather_predictions_with_wall_clock(
            coros, 47338, budget, standby=lambda: roster(None, "research", bot._standby_forecaster_llm)
        )
        (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("WALLCLOCK_ABORT:")]
        standby = "cancelled" if script.get(_STANDBY) == "hang" else "completed"
        assert expected in line
        assert line.endswith(f" standby={standby}")


async def _answer() -> ReasonedPrediction[Any]:
    return ReasonedPrediction(prediction_value=0.5, reasoning="Model: standby\n\nok")


class TestTheStandbyNeverCostsTheStacker:
    """Queue 6: the standby starts only with the stacking floor left beyond its own deadline, the same floor
    ``_skip_stacking_for_budget`` applies, so it never causes a stacker skip the roster alone would not have."""

    @pytest.mark.parametrize("strategy", list(AggregationStrategy))
    @pytest.mark.parametrize("close_limited", [True, False])
    def test_the_floor_is_the_stackers_own(self, strategy: AggregationStrategy, close_limited: bool) -> None:
        pipeline = MagicMock(strategy=strategy)
        budget = MagicMock(close_limited=close_limited)
        stacking = strategy in (AggregationStrategy.STACKING, AggregationStrategy.CONDITIONAL_STACKING)
        extra = stacking_route._stacking_budget_required_s(pipeline) if stacking and close_limited else 0.0
        assert stacking_route.stacking_budget_floor_s(pipeline, budget) == WALL_CLOCK_STACKING_MIN_BUDGET + extra

    @pytest.mark.parametrize("close_limited", [True, False])
    @pytest.mark.parametrize("margin", [-20.0, 20.0])
    def test_a_started_standby_leaves_the_stacker_its_floor(
        self, close_limited: bool, margin: float, caplog: pytest.LogCaptureFixture
    ) -> None:
        bot = _bot()
        bot._pipeline.strategy = AggregationStrategy.CONDITIONAL_STACKING
        floor = stacking_route.stacking_budget_floor_s(bot._pipeline, MagicMock(close_limited=close_limited))
        remaining = FREE_TIER_STANDBY_SOFT_DEADLINE_S + floor + margin
        budget = QuestionTimeBudget(
            total_s=remaining, started_at=time.monotonic(), close_time=None, close_limited=close_limited
        )
        started: list[bool] = []

        async def _run() -> None:
            dropped = asyncio.create_task(asyncio.sleep(0))
            await dropped
            task = bot._start_standby(_answer, dropped=dropped, task_model={}, qid=47338, time_budget=budget)
            started.append(task is not None)
            if task is not None:
                await task

        asyncio.run(_run())
        assert started == [margin > 0]
        if margin > 0:
            # Had the standby used its whole deadline, the stacker would still see its floor.
            after = QuestionTimeBudget(
                total_s=remaining - FREE_TIER_STANDBY_SOFT_DEADLINE_S - 1,
                started_at=time.monotonic(),
                close_time=None,
                close_limited=close_limited,
            )
            assert not stacking_route._skip_stacking_for_budget(bot._pipeline, _question(), 47338, after)

    def test_the_review_case_a_close_limited_stack_is_not_started_on_the_static_floor(self) -> None:
        """300 + 90 + 20 s left on a close-limited budget under stacking: the old rule started the standby."""
        bot = _bot()
        bot._pipeline.strategy = AggregationStrategy.CONDITIONAL_STACKING
        budget = QuestionTimeBudget(
            total_s=FREE_TIER_STANDBY_SOFT_DEADLINE_S + WALL_CLOCK_STACKING_MIN_BUDGET + 20,
            started_at=time.monotonic(),
            close_time=None,
            close_limited=True,
        )

        async def _run() -> object:
            dropped = asyncio.create_task(asyncio.sleep(0))
            await dropped
            return bot._start_standby(_answer, dropped=dropped, task_model={}, qid=47338, time_budget=budget)

        assert asyncio.run(_run()) is None


class TestTheRealSoftDeadline:
    @pytest.mark.asyncio
    async def test_a_slow_slot_at_its_soft_deadline_starts_the_standby_which_has_its_own(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="metaculus_bot.forecaster")
        monkeypatch.setattr("metaculus_bot.forecaster.FORECASTER_SOFT_DEADLINE", 0.2)
        monkeypatch.setattr("metaculus_bot.forecaster.FREE_TIER_STANDBY_SOFT_DEADLINE_S", 0.2)
        monkeypatch.setattr("metaculus_bot.stacking_route.WALL_CLOCK_STACKING_MIN_BUDGET", 0)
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
        monkeypatch.setattr("metaculus_bot.stacking_route.WALL_CLOCK_STACKING_MIN_BUDGET", 0)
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
    def test_the_chosen_lists(self) -> None:
        """Queue 8: lightning took the slot of the withdrawn muse-ember, and nemotron-3-nano-omni, the one other model
        that landed its probe forecasts (10 of 10, slowest 276 s), is the standby. It runs no support role."""
        assert FREE_TIER_STANDBY_FORECASTER_MODEL == "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
        assert FREE_TIER_SUPPORT_MODEL_FALLBACKS == (
            "openrouter/nvidia/nemotron-3.5-lightning:free",
            "openrouter/google/gemma-4-26b-a4b-it:free",
            "openrouter/z-ai/glm-5.3:free",
        )
        assert FREE_TIER_STANDBY_FORECASTER_MODEL not in {
            *FREE_TIER_FORECASTER_MODELS,
            FREE_TIER_SUPPORT_MODEL,
            *FREE_TIER_SUPPORT_MODEL_FALLBACKS,
            FREE_TIER_STRUCTURED_SUPPORT_MODEL,
            *FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
        }

    def test_the_standby_deadline_clears_its_slowest_probe(self) -> None:
        assert FREE_TIER_STANDBY_SOFT_DEADLINE_S >= 1.5 * 276
        assert FREE_TIER_STANDBY_SOFT_DEADLINE_S < FORECASTER_SOFT_DEADLINE

    def test_paid_has_no_standby(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(FORECASTER_FREE_TIER_ENABLED_ENV, raising=False)
        assert llm_configs.build_standby_forecaster_llm() is None
        assert live_free_forecaster_slugs() == frozenset()

    def test_free_builds_the_standby_as_a_slot_but_no_live_slot(self, free_mode: None) -> None:
        standby = llm_configs.build_standby_forecaster_llm()
        assert standby is not None
        assert standby.model == FREE_TIER_STANDBY_FORECASTER_MODEL
        assert standby.allowed_tries == 1  # a slot's config, not a support role's
        assert live_free_forecaster_slugs() == frozenset(FREE_TIER_FORECASTER_MODELS)

    def test_no_support_role_calls_the_standbys_model(self, free_mode: None) -> None:
        roles = sorted(FREE_ROUTABLE_SUPPORT_ROLES)
        for llm in (llm_configs._build_parser_llm(), *(build_free_support_llm(r, structured=False) for r in roles)):
            assert isinstance(llm, FreeSupportLlm)
            assert FREE_TIER_STANDBY_FORECASTER_MODEL not in {llm.model, llm.alternate_model}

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
