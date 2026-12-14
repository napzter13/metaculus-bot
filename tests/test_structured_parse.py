"""Direct tests for metaculus_bot.structured_parse.

Exercises the real parse_structured (no mocking of parse_structured itself).
Covers:
  - constrained happy path (non-list BinaryPrediction)
  - list wrappers unwrap (list[Percentile], list[OptionProbability])
  - fallback path to forecasting_tools.structure_output on runtime error
  - fallback path on malformed JSON (model_validate_json raises)
  - F2 regression: constrained GeneralLlm is constructed with parser_llm.model
  - open-bound preservation: negative / huge values pass through the wrapper
    round-trip verbatim (no clamping).
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from forecasting_tools import BinaryPrediction, GeneralLlm
from forecasting_tools.data_models.numeric_report import Percentile

from metaculus_bot import structured_parse as sp
from metaculus_bot.simple_types import OptionProbability
from metaculus_bot.structured_parse import (
    BinProbability,
    BinProbabilityListWrapper,
    DatePercentileListWrapper,
    IsoDatePercentile,
    OptionProbabilityListWrapper,
    PercentileListWrapper,
    parse_structured,
)


@pytest.fixture
def parser_llm():
    """A real GeneralLlm instance used ONLY as the fallback-path model.

    Its .model attribute (`test-parser-model/slug`) is what parse_structured
    threads into _build_constrained_llm — we assert that in
    test_constrained_llm_receives_parser_model_slug.
    """
    llm = MagicMock(spec=GeneralLlm)
    llm.model = "openrouter/some/other-model"
    llm.allowed_tries = 3  # UTILITY_MODEL_CONFIG's, as the real parser has
    return llm


def _patch_build_constrained_llm(canned_response: str | Exception) -> MagicMock:
    """Return a MagicMock stand-in for the constrained GeneralLlm.

    Its .invoke() returns/raises canned_response. The caller is responsible for
    the patch context.
    """
    constrained = MagicMock(spec=GeneralLlm)
    if isinstance(canned_response, Exception):
        constrained.invoke = AsyncMock(side_effect=canned_response)
    else:
        constrained.invoke = AsyncMock(return_value=canned_response)
    return constrained


class TestConstrainedHappyPath:
    """Constrained primary path succeeds and returns the parsed model."""

    @pytest.mark.asyncio
    async def test_non_list_binary_prediction(self, parser_llm):
        """BinaryPrediction (non-list output_type) round-trips through model_validate_json."""
        constrained = _patch_build_constrained_llm('{"prediction_in_decimal": 0.42}')
        with patch.object(sp, "_build_constrained_llm", return_value=constrained) as build_mock:
            result = await parse_structured("some reasoning text", BinaryPrediction, parser_llm)

        assert isinstance(result, BinaryPrediction)
        assert result.prediction_in_decimal == 0.42
        # F2: constrained LLM was built with the parser_llm's own model slug
        build_mock.assert_called_once()
        _, model_arg = build_mock.call_args[0]
        assert model_arg == parser_llm.model


class TestListWrapperUnwrap:
    """Both list wrappers unwrap to raw list[T] on the constrained path."""

    @pytest.mark.asyncio
    async def test_percentile_list_wrapper_unwrap(self, parser_llm):
        canned = (
            '{"percentiles": ['
            '{"percentile": 0.1, "value": 10.0},'
            '{"percentile": 0.5, "value": 50.0},'
            '{"percentile": 0.9, "value": 90.0}'
            "]}"
        )
        constrained = _patch_build_constrained_llm(canned)
        with patch.object(sp, "_build_constrained_llm", return_value=constrained):
            result = await parse_structured("txt", list[Percentile], parser_llm)

        assert isinstance(result, list)
        assert len(result) == 3
        assert all(isinstance(p, Percentile) for p in result)
        assert result[0].percentile == 0.1
        assert result[0].value == 10.0
        assert result[2].percentile == 0.9
        assert result[2].value == 90.0

    @pytest.mark.asyncio
    async def test_option_probability_list_wrapper_unwrap(self, parser_llm):
        canned = '{"options": [{"option_name": "A", "probability": 0.6},{"option_name": "B", "probability": 0.4}]}'
        constrained = _patch_build_constrained_llm(canned)
        with patch.object(sp, "_build_constrained_llm", return_value=constrained):
            result = await parse_structured("txt", list[OptionProbability], parser_llm)

        assert isinstance(result, list)
        assert len(result) == 2
        assert all(isinstance(o, OptionProbability) for o in result)
        assert result[0].option_name == "A"
        assert result[0].probability == 0.6
        assert result[1].option_name == "B"
        assert result[1].probability == 0.4


class TestConstrainedLlmReceivesParserModel:
    """F2 regression: _build_constrained_llm is threaded parser_llm.model, not a hardcoded slug."""

    @pytest.mark.asyncio
    async def test_constrained_llm_receives_parser_model_slug(self, parser_llm):
        """The parser_llm's rotated model slug flows through to the constrained LLM builder."""
        parser_llm.model = "openrouter/some/other-model"
        constrained = _patch_build_constrained_llm('{"prediction_in_decimal": 0.5}')
        with patch.object(sp, "_build_constrained_llm", return_value=constrained) as build_mock:
            await parse_structured("txt", BinaryPrediction, parser_llm)

        build_mock.assert_called_once()
        # (response_format_model, parser_model) is the positional signature.
        _, model_arg = build_mock.call_args[0]
        assert model_arg == "openrouter/some/other-model"


class TestFallbackGuarantee:
    """The structure_output fallback fires on runtime error OR malformed JSON."""

    @pytest.mark.asyncio
    async def test_runtime_error_falls_back_to_structure_output(self, parser_llm):
        """Constrained invoke raises RuntimeError → fallback invoked with original output_type + text."""
        constrained = _patch_build_constrained_llm(RuntimeError("provider blew up"))
        fallback = AsyncMock(return_value=BinaryPrediction(prediction_in_decimal=0.3))
        with (
            patch.object(sp, "_build_constrained_llm", return_value=constrained),
            patch.object(sp, "structure_output", new=fallback),
        ):
            result = await parse_structured("original text", BinaryPrediction, parser_llm, prompt_notes="notes")

        assert isinstance(result, BinaryPrediction)
        assert result.prediction_in_decimal == 0.3
        fallback.assert_awaited_once()
        # Verify the ORIGINAL output_type and text propagate to the fallback.
        await_args = fallback.await_args
        assert await_args is not None
        call_kwargs = await_args.kwargs
        assert call_kwargs["text_to_structure"] == "original text"
        assert call_kwargs["output_type"] is BinaryPrediction
        assert call_kwargs["model"] is parser_llm
        assert call_kwargs["additional_instructions"] == "notes"

    @pytest.mark.asyncio
    async def test_malformed_json_falls_back_to_structure_output(self, parser_llm):
        """Constrained invoke returns bad JSON → model_validate_json raises → same fallback."""
        constrained = _patch_build_constrained_llm("this is not JSON at all {")
        fallback_result = [Percentile(percentile=0.5, value=42.0)]
        fallback = AsyncMock(return_value=fallback_result)
        with (
            patch.object(sp, "_build_constrained_llm", return_value=constrained),
            patch.object(sp, "structure_output", new=fallback),
        ):
            result = await parse_structured("t", list[Percentile], parser_llm)

        assert result is fallback_result
        fallback.assert_awaited_once()
        await_args = fallback.await_args
        assert await_args is not None
        assert await_args.kwargs["output_type"] == list[Percentile]

    @pytest.mark.asyncio
    async def test_wrapper_json_validation_error_falls_back(self, parser_llm):
        """Constrained returns JSON that parses but fails Percentile validation → fallback."""
        # A percentile outside [0,1] makes PercentileListWrapper.model_validate_json raise.
        canned = '{"percentiles": [{"percentile": 1.5, "value": 10.0}]}'
        constrained = _patch_build_constrained_llm(canned)
        fallback_result = [Percentile(percentile=0.5, value=99.0)]
        fallback = AsyncMock(return_value=fallback_result)
        with (
            patch.object(sp, "_build_constrained_llm", return_value=constrained),
            patch.object(sp, "structure_output", new=fallback),
        ):
            result = await parse_structured("t", list[Percentile], parser_llm)

        assert result is fallback_result


class TestOpenBoundPreservation:
    """Percentile values outside a nominal range survive the wrapper round-trip verbatim."""

    @pytest.mark.asyncio
    async def test_negative_and_huge_values_pass_through_verbatim(self, parser_llm):
        """Extreme values (negative, 1e18) survive PercentileListWrapper unwrap — no clamping."""
        canned = (
            '{"percentiles": ['
            '{"percentile": 0.05, "value": -1000000.0},'
            '{"percentile": 0.5, "value": 42.0},'
            '{"percentile": 0.95, "value": 1e18}'
            "]}"
        )
        constrained = _patch_build_constrained_llm(canned)
        with patch.object(sp, "_build_constrained_llm", return_value=constrained):
            result = await parse_structured("txt", list[Percentile], parser_llm)

        assert len(result) == 3
        assert result[0].value == -1000000.0
        assert result[1].value == 42.0
        assert result[2].value == 1e18


class TestWrapperHelpers:
    """Direct wrapper-model coverage (unwrap paths are exercised via parse_structured above)."""

    def test_percentile_list_wrapper_shape(self):
        w = PercentileListWrapper(percentiles=[Percentile(percentile=0.5, value=1.0)])
        assert len(w.percentiles) == 1
        assert w.percentiles[0].value == 1.0

    def test_option_probability_list_wrapper_shape(self):
        w = OptionProbabilityListWrapper(
            options=[OptionProbability(option_name="A", probability=0.7)],
        )
        assert len(w.options) == 1
        assert w.options[0].option_name == "A"


class TestDatePercentileWrapper:
    """The date salvage rung reads ``value`` through the repo's one date parser, never pydantic's.

    forecasting-tools' own date template lets pydantic coerce the value (a date-only string lands
    at midnight naive, a bare integer becomes a 1970 unix timestamp) and then calls ``.timestamp()``
    on the naive result, which is host-local time. ``IsoDatePercentile`` routes the raw string
    through ``numeric.date_axis.parse_forecast_date`` instead.
    """

    @pytest.mark.asyncio
    async def test_a_naive_date_only_value_parses_to_noon_utc_under_a_non_utc_host_tz(
        self, parser_llm, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        canned = (
            '{"percentiles": ['
            '{"percentile": 0.1, "value": "2026-09-16"},'
            '{"percentile": 0.5, "value": "2026-09-17T09:30:00"},'
            '{"percentile": 0.9, "value": "2026-09-18T00:00:00Z"}'
            "]}"
        )
        constrained = _patch_build_constrained_llm(canned)
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        time.tzset()
        try:
            with patch.object(sp, "_build_constrained_llm", return_value=constrained):
                result = await parse_structured("txt", list[IsoDatePercentile], parser_llm)
        finally:
            monkeypatch.delenv("TZ")
            time.tzset()

        assert [type(item) for item in result] == [IsoDatePercentile] * 3
        assert result[0].value == datetime(2026, 9, 16, 12, tzinfo=UTC)
        assert result[1].value == datetime(2026, 9, 17, 9, 30, tzinfo=UTC)
        assert result[2].value == datetime(2026, 9, 18, tzinfo=UTC)
        # The epoch the numeric pipeline will run on is the UTC one, whatever the host clock says.
        assert result[0].value.timestamp() == datetime(2026, 9, 16, 12, tzinfo=UTC).timestamp()

    @pytest.mark.asyncio
    async def test_a_bare_number_or_truncated_date_fails_the_constrained_path(self, parser_llm) -> None:
        """pydantic would read ``2027`` as a unix timestamp; the wrapper refuses, so the constrained
        path fails and the ``structure_output`` fallback (typed on the same model) gets its turn."""
        for bad in (
            '{"percentiles": [{"percentile": 0.5, "value": 2027}]}',
            '{"percentiles": [{"percentile": 0.5, "value": "2027-06-1"}]}',
        ):
            constrained = _patch_build_constrained_llm(bad)
            fallback = AsyncMock(return_value=[])
            with (
                patch.object(sp, "_build_constrained_llm", return_value=constrained),
                patch.object(sp, "structure_output", new=fallback),
            ):
                await parse_structured("t", list[IsoDatePercentile], parser_llm)
            fallback.assert_awaited_once()
            assert fallback.await_args is not None
            assert fallback.await_args.kwargs["output_type"] == list[IsoDatePercentile]

    def test_wrapper_shape_and_dispatch(self) -> None:
        w = DatePercentileListWrapper.model_validate({"percentiles": [{"percentile": 0.5, "value": "2026-09-16"}]})
        assert w.percentiles[0].value == datetime(2026, 9, 16, 12, tzinfo=UTC)
        assert sp._get_wrapper_type(list[IsoDatePercentile]) == (DatePercentileListWrapper, "percentiles")
        assert sp._get_wrapper_type(list[Percentile]) == (PercentileListWrapper, "percentiles")


class TestBinProbabilityWrapper:
    """The per-bin salvage rung: ``list[BinProbability]`` needs its own wrapper, or the constrained
    schema falls back to a bare list and the parser LLM's output is unconstrained."""

    @pytest.mark.asyncio
    async def test_bin_probability_list_wrapper_unwrap(self, parser_llm) -> None:
        canned = (
            '{"bins": ['
            '{"label": "below_range", "probability": 0.1},'
            '{"label": "2026-09-16", "probability": 0.6},'
            '{"label": "above_range", "probability": 0.3}'
            "]}"
        )
        constrained = _patch_build_constrained_llm(canned)
        with patch.object(sp, "_build_constrained_llm", return_value=constrained) as build_mock:
            result = await parse_structured("txt", list[BinProbability], parser_llm)

        assert [type(item) for item in result] == [BinProbability] * 3
        assert [(item.label, item.probability) for item in result] == [
            ("below_range", 0.1),
            ("2026-09-16", 0.6),
            ("above_range", 0.3),
        ]
        schema_model, _ = build_mock.call_args[0]
        assert schema_model is BinProbabilityListWrapper

    @pytest.mark.asyncio
    async def test_a_malformed_bin_list_falls_back_on_the_same_output_type(self, parser_llm) -> None:
        constrained = _patch_build_constrained_llm('{"bins": [{"label": "0"}]}')
        fallback = AsyncMock(return_value=[])
        with (
            patch.object(sp, "_build_constrained_llm", return_value=constrained),
            patch.object(sp, "structure_output", new=fallback),
        ):
            await parse_structured("t", list[BinProbability], parser_llm)
        fallback.assert_awaited_once()
        assert fallback.await_args is not None
        assert fallback.await_args.kwargs["output_type"] == list[BinProbability]

    def test_wrapper_shape_and_dispatch(self) -> None:
        w = BinProbabilityListWrapper.model_validate({"bins": [{"label": "7", "probability": 1.0}]})
        assert w.bins[0].label == "7"
        assert w.bins[0].probability == 1.0
        assert sp._get_wrapper_type(list[BinProbability]) == (BinProbabilityListWrapper, "bins")


class TestListWrapperTable:
    """One table maps a list item type to its wrapper AND the wrapper's list field. Two parallel dispatch
    chains let a wrapper land in one and miss the other, which fell off the end of the constrained path
    into a second paid ``structure_output`` call with nothing logged."""

    def test_every_wrapper_field_is_the_list_of_its_item_type(self) -> None:
        assert set(sp._LIST_WRAPPERS) == {Percentile, IsoDatePercentile, OptionProbability, BinProbability}
        for item_type, (wrapper, list_field) in sp._LIST_WRAPPERS.items():
            assert wrapper.model_fields[list_field].annotation == list[item_type], (item_type, wrapper, list_field)

    def test_a_non_list_or_unknown_item_type_has_no_wrapper(self) -> None:
        assert sp._get_wrapper_type(BinaryPrediction) is None
        assert sp._get_wrapper_type(list[BinaryPrediction]) is None


class TestTheSalvageFitsTheDeadline:
    """Review of 5438c41: the constrained call must leave the plain parse time to land before the deadline."""

    @pytest.mark.asyncio
    async def test_no_deadline_keeps_the_full_cap(self, parser_llm):
        constrained = _patch_build_constrained_llm('{"prediction_in_decimal": 0.42}')
        with patch.object(sp, "_build_constrained_llm", return_value=constrained) as build_mock:
            await parse_structured("text", BinaryPrediction, parser_llm)
        assert build_mock.call_args.kwargs["timeout"] == sp.STRUCTURED_PARSE_CONSTRAINED_TIMEOUT_S

    @pytest.mark.asyncio
    async def test_a_near_deadline_shrinks_the_constrained_call(self, parser_llm):
        constrained = _patch_build_constrained_llm('{"prediction_in_decimal": 0.42}')
        left = sp.plain_parse_reserve_s(parser_llm) + 40
        with (
            patch.object(sp, "_build_constrained_llm", return_value=constrained) as build_mock,
            sp.parse_deadline(time.monotonic() + left),
        ):
            await parse_structured("text", BinaryPrediction, parser_llm)
        timeout = build_mock.call_args.kwargs["timeout"]
        assert 35 < timeout <= 40, "the call gets what is left after the plain parse's reserve"

    @pytest.mark.asyncio
    async def test_too_little_left_goes_straight_to_the_plain_parse(self, parser_llm):
        fallback = AsyncMock(return_value=BinaryPrediction(prediction_in_decimal=0.3))
        left = sp.plain_parse_reserve_s(parser_llm) + sp.STRUCTURED_PARSE_MIN_CONSTRAINED_S - 5
        with (
            patch.object(sp, "_build_constrained_llm") as build_mock,
            patch.object(sp, "structure_output", new=fallback),
            sp.parse_deadline(time.monotonic() + left),
        ):
            result = await parse_structured("text", BinaryPrediction, parser_llm)
        assert result.prediction_in_decimal == 0.3
        build_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_hung_constrained_call_is_cut_at_its_budget(self, parser_llm, monkeypatch: pytest.MonkeyPatch):
        """The per-request timeout is litellm's; the wait_for is what actually holds the line."""
        monkeypatch.setattr(sp, "plain_parse_reserve_s", lambda _parser: 0.0)
        monkeypatch.setattr(sp, "STRUCTURED_PARSE_MIN_CONSTRAINED_S", 0.01)

        async def hang(*_: object, **__: object) -> str:
            await asyncio.sleep(30)
            return "{}"

        constrained = MagicMock(spec=GeneralLlm)
        constrained.invoke = hang
        fallback = AsyncMock(return_value=BinaryPrediction(prediction_in_decimal=0.3))
        started = time.monotonic()
        with (
            patch.object(sp, "_build_constrained_llm", return_value=constrained),
            patch.object(sp, "structure_output", new=fallback),
            sp.parse_deadline(time.monotonic() + 0.3),
        ):
            result = await parse_structured("text", BinaryPrediction, parser_llm)
        assert result.prediction_in_decimal == 0.3
        assert time.monotonic() - started < 10

    def test_nested_deadlines_keep_the_earlier(self):
        with sp.parse_deadline(100.0):
            with sp.parse_deadline(200.0):
                assert sp._PARSE_DEADLINE.get() == 100.0
            with sp.parse_deadline(50.0):
                assert sp._PARSE_DEADLINE.get() == 50.0
        assert sp._PARSE_DEADLINE.get() is None


class TestThePlainParseReserve:
    """Review of ac4b9c6: the reserve comes from the parser's own retries and stand-in, not a flat guess."""

    @pytest.mark.parametrize(("tries", "ceiling"), [(1, 0.0), (2, 10.0), (3, 30.0), (4, 70.0), (5, 130.0)])
    def test_the_backoff_ceiling(self, tries: int, ceiling: float) -> None:
        assert sp.retry_backoff_ceiling_s(tries) == ceiling

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tries", [2, 3, 5])
    async def test_the_ceiling_is_forecasting_tools_own_worst_case(
        self, tries: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An invoke that always fails, its random waits pinned to their upper bound: what it sleeps is the ceiling."""
        import random

        slept: list[float] = []
        real_sleep = asyncio.sleep

        async def _record(seconds: float, *args: object) -> None:
            if seconds >= 1:
                slept.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(random, "uniform", lambda _low, high: high)
        monkeypatch.setattr(asyncio, "sleep", _record)
        llm = GeneralLlm(model="openrouter/vendor/parser:free", allowed_tries=tries)
        monkeypatch.setattr(llm, "_mockable_direct_call_to_model", AsyncMock(side_effect=RuntimeError("429")))
        with pytest.raises(RuntimeError):
            await llm.invoke("p")
        assert len(slept) == tries - 1
        assert sum(slept) == sp.retry_backoff_ceiling_s(tries)

    @pytest.mark.asyncio
    async def test_structure_outputs_own_tries_are_forecasting_tools_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The plain parse on a parser that always fails: its tries and sleeps are what the reserve counts."""
        import random

        slept: list[float] = []
        real_sleep = asyncio.sleep

        async def _record(seconds: float, *args: object) -> None:
            if seconds >= 1:
                slept.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(random, "uniform", lambda _low, high: high)
        monkeypatch.setattr(asyncio, "sleep", _record)
        llm = GeneralLlm(model="openrouter/vendor/parser:free", allowed_tries=2)
        direct = AsyncMock(side_effect=RuntimeError("429"))
        monkeypatch.setattr(llm, "_mockable_direct_call_to_model", direct)
        with pytest.raises(RuntimeError):
            await sp.structure_output("text", BinaryPrediction, model=llm)
        assert direct.await_count == sp.FT_STRUCTURE_OUTPUT_TRIES * 2
        backoff = sp.FT_STRUCTURE_OUTPUT_TRIES * sp.retry_backoff_ceiling_s(2)
        assert sum(slept) == backoff + (sp.FT_STRUCTURE_OUTPUT_TRIES - 1) * sp.FT_STRUCTURE_OUTPUT_RETRY_SLEEP_S

    @pytest.mark.parametrize(("tries", "ceiling"), [(1, 0.0), (3, 30.0), (4, 70.0)])
    def test_a_parser_without_a_stand_in_reserves_one_ladder(self, parser_llm, tries: int, ceiling: float) -> None:
        parser_llm.allowed_tries = tries
        ladder = ceiling + tries * sp.STRUCTURED_PARSE_FAILED_TRY_S
        expected = 3 * ladder + 2 * 1.0 + sp.STRUCTURED_PARSE_PLAIN_CALL_S
        assert sp.plain_parse_reserve_s(parser_llm) == expected

    def test_a_free_parser_with_a_stand_in_reserves_two_ladders(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from metaculus_bot import free_roster, llm_configs
        from metaculus_bot.constants import FORECASTER_FREE_TIER_ENABLED_ENV
        from metaculus_bot.fallback_openrouter import FreeSupportLlm

        monkeypatch.setenv(FORECASTER_FREE_TIER_ENABLED_ENV, "true")
        monkeypatch.setenv("OPENROUTER_API_KEY", "personal-test-key")
        free_roster.reset_free_roster_swaps()
        parser = llm_configs._build_parser_llm()
        assert isinstance(parser, FreeSupportLlm)
        assert parser.alternate_model is not None
        assert parser.allowed_tries == 3
        ladder = 30.0 + 3 * sp.STRUCTURED_PARSE_FAILED_TRY_S
        assert sp.plain_parse_reserve_s(parser) == 3 * 2 * ladder + 2 * 1.0 + sp.STRUCTURED_PARSE_PLAIN_CALL_S

    @pytest.mark.asyncio
    async def test_a_stand_in_shrinks_the_constrained_call_further(self, parser_llm) -> None:
        """Same time left: the constrained call still runs for the plain parser, and is skipped once a stand-in's
        ladder must fit too."""
        left = sp.plain_parse_reserve_s(parser_llm) + sp.STRUCTURED_PARSE_MIN_CONSTRAINED_S + 5
        free_parser = MagicMock(spec=GeneralLlm)
        free_parser.model = parser_llm.model
        free_parser.allowed_tries = 3
        free_parser.alternate_model = "openrouter/vendor/stand-in:free"
        fallback = AsyncMock(return_value=BinaryPrediction(prediction_in_decimal=0.3))
        constrained = _patch_build_constrained_llm('{"prediction_in_decimal": 0.42}')
        for parser, expect_constrained in ((parser_llm, True), (free_parser, False)):
            with (
                patch.object(sp, "_build_constrained_llm", return_value=constrained) as build_mock,
                patch.object(sp, "structure_output", new=fallback),
                sp.parse_deadline(time.monotonic() + left),
            ):
                await parse_structured("text", BinaryPrediction, parser)
            assert build_mock.called is expect_constrained
