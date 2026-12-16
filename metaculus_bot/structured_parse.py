"""Structured parser with strict json_schema and framework fallback.

Primary path: invoke a constrained LLM with response_format set to a strict
json_schema wrapper, plus provider.require_parameters=true to prevent silent
schema drops on OpenRouter.

Fallback: on any failure (validation, refusal, truncation, provider error),
fall back to forecasting_tools.structure_output (today's exact behavior).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator
from contextvars import ContextVar
from typing import get_args, get_origin

from forecasting_tools import GeneralLlm, structure_output
from forecasting_tools.data_models.numeric_report import DatePercentile, Percentile
from pydantic import BaseModel, field_validator

from metaculus_bot.constants import (
    FT_RETRY_WAIT_MAX_S,
    FT_RETRY_WAIT_MIN_S,
    FT_RETRY_WAIT_MULTIPLIER_S,
    FT_STRUCTURE_OUTPUT_RETRY_SLEEP_S,
    FT_STRUCTURE_OUTPUT_TRIES,
    STRUCTURED_PARSE_CONSTRAINED_TIMEOUT_S,
    STRUCTURED_PARSE_FAILED_TRY_S,
    STRUCTURED_PARSE_MIN_CONSTRAINED_S,
    STRUCTURED_PARSE_PLAIN_CALL_S,
)
from metaculus_bot.fallback_openrouter import build_llm_with_openrouter_fallback
from metaculus_bot.numeric.date_axis import parse_forecast_date
from metaculus_bot.simple_types import OptionProbability

logger = logging.getLogger(__name__)

# The monotonic time this forecaster must be done by (forecaster._forecaster_with_soft_deadline sets it for the
# task it runs); None outside a forecaster (stacker, tests), where the constrained call keeps its full cap.
_PARSE_DEADLINE: ContextVar[float | None] = ContextVar("structured_parse_deadline", default=None)


@contextlib.contextmanager
def parse_deadline(deadline: float) -> Iterator[None]:
    """Every ``parse_structured`` in this context (and the tasks it creates) fits inside ``deadline``.

    Nested, the earlier deadline wins: the forecaster's soft deadline narrows the question's wall.
    """
    outer = _PARSE_DEADLINE.get()
    token = _PARSE_DEADLINE.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _PARSE_DEADLINE.reset(token)


def seconds_to_parse_deadline() -> float | None:
    """Time left before this forecaster's deadline (``parse_deadline``); None outside a forecaster."""
    deadline = _PARSE_DEADLINE.get()
    return None if deadline is None else deadline - time.monotonic()


def retry_backoff_ceiling_s(allowed_tries: int) -> float:
    """The longest one ``GeneralLlm.invoke`` can sleep between its ``allowed_tries`` tries (forecasting-tools)."""
    return sum(
        max(FT_RETRY_WAIT_MIN_S, min(FT_RETRY_WAIT_MULTIPLIER_S * 2 ** (attempt - 1), FT_RETRY_WAIT_MAX_S))
        for attempt in range(1, allowed_tries)
    )


def plain_parse_reserve_s(parser_llm: GeneralLlm) -> float:
    """What the plain parse needs to land after a 429 storm: ``structure_output``'s tries, each a parser invoke
    whose every try fails fast with the worst backoff, then one successful call. A free parser
    (``FreeSupportLlm``) carries a stand-in it retries a 429 on with the same ``allowed_tries``, so each invoke
    runs its ladder twice. Live 2026-12-14, four parses the parser and its stand-in both refused took 119 to
    130 s, the mean of this ladder (docs/value_extraction.md "The deadline cap")."""
    legs = 2 if getattr(parser_llm, "alternate_model", None) is not None else 1
    tries = parser_llm.allowed_tries
    ladder = retry_backoff_ceiling_s(tries) + tries * STRUCTURED_PARSE_FAILED_TRY_S
    outer = (
        FT_STRUCTURE_OUTPUT_TRIES * legs * ladder + (FT_STRUCTURE_OUTPUT_TRIES - 1) * FT_STRUCTURE_OUTPUT_RETRY_SLEEP_S
    )
    return outer + STRUCTURED_PARSE_PLAIN_CALL_S


def _constrained_budget(parser_llm: GeneralLlm) -> float | None:
    """Seconds for the constrained call, or None to skip it: the plain parse needs the time left."""
    deadline = _PARSE_DEADLINE.get()
    if deadline is None:
        return STRUCTURED_PARSE_CONSTRAINED_TIMEOUT_S
    room = deadline - time.monotonic() - plain_parse_reserve_s(parser_llm)
    if room < STRUCTURED_PARSE_MIN_CONSTRAINED_S:
        return None
    return min(STRUCTURED_PARSE_CONSTRAINED_TIMEOUT_S, room)


# ---------------------------------------------------------------------------
# Wrapper models for list types (response_format requires a single BaseModel)
# ---------------------------------------------------------------------------


class IsoDatePercentile(DatePercentile):
    """forecasting-tools' ``DatePercentile`` whose ``value`` is read by the repo's one date parser.

    The framework's own date template parses a ``value`` with pydantic's datetime coercion, which
    leaves a date-only string at midnight naive and a bare integer as a unix timestamp, and then
    calls ``.timestamp()`` on the naive result, which is host-local time (an 8-hour error on a
    Pacific laptop; correct on a UTC runner by accident). Routing the raw string through
    ``numeric.date_axis.parse_forecast_date`` instead gives the LLM salvage rung the same semantics as
    the block rung: strict ISO-8601, a naive time read as UTC, a date-only value at noon UTC so it
    lands inside its day bin, and a loud failure on anything else. The parser LLM's constrained
    schema still asks for a date-time string, since that is what ``DatePercentile`` declares.
    """

    @field_validator("value", mode="before")
    @classmethod
    def _parse_forecast_date(cls, value: object) -> object:
        if isinstance(value, str):
            return parse_forecast_date(value)
        raise ValueError(f"DatePercentile.value must be an ISO-8601 date string, got {value!r}")


class PercentileListWrapper(BaseModel):
    """Wrapper for list[Percentile] to satisfy json_schema response_format."""

    percentiles: list[Percentile]


class DatePercentileListWrapper(BaseModel):
    """Wrapper for list[IsoDatePercentile] to satisfy json_schema response_format."""

    percentiles: list[IsoDatePercentile]


class OptionProbabilityListWrapper(BaseModel):
    """Wrapper for list[OptionProbability] to satisfy json_schema response_format."""

    options: list[OptionProbability]


class BinProbability(BaseModel):
    """One bin of a per-bin declaration as the salvage rung reads it: the label the rationale used
    beside its probability. ``value_extraction.extract_pmf`` folds the label onto the grid's keys,
    so this carries the text as written rather than a matched bin."""

    label: str
    probability: float


class BinProbabilityListWrapper(BaseModel):
    """Wrapper for list[BinProbability] to satisfy json_schema response_format."""

    bins: list[BinProbability]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


# Why: one table ties an item type to its wrapper AND list field; see docs/value_extraction.md "The LLM salvage rung".
_LIST_WRAPPERS: dict[type, tuple[type[BaseModel], str]] = {
    Percentile: (PercentileListWrapper, "percentiles"),
    IsoDatePercentile: (DatePercentileListWrapper, "percentiles"),
    OptionProbability: (OptionProbabilityListWrapper, "options"),
    BinProbability: (BinProbabilityListWrapper, "bins"),
}


def _get_wrapper_type(output_type: type) -> tuple[type[BaseModel], str] | None:
    """The ``(wrapper model, list field)`` pair for a ``list[X]`` output type, else None."""
    if get_origin(output_type) is not list:
        return None
    (item_type,) = get_args(output_type)
    return _LIST_WRAPPERS.get(item_type)


def _build_constrained_llm(
    response_format_model: type[BaseModel],
    parser_model: str,
    *,
    timeout: float = STRUCTURED_PARSE_CONSTRAINED_TIMEOUT_S,
) -> GeneralLlm:
    """Build a parser LLM with strict json_schema response_format.

    Uses the same donated-key fallback chain as the production PARSER_LLM.
    The extra_body provider.require_parameters=true ensures OpenRouter rejects
    the request rather than silently dropping the schema.

    ``allowed_tries=1`` + ``timeout`` (at most ``STRUCTURED_PARSE_CONSTRAINED_TIMEOUT_S``, less when the
    forecaster's deadline is near: ``_constrained_budget``) bounds the constrained primary so the
    ``structure_output`` fallback always has budget within the forecaster's deadline; without that cap a
    stuck primary can consume the entire deadline and cancel the coroutine before the fallback runs (F1).
    """
    return build_llm_with_openrouter_fallback(
        parser_model,
        # Why: one CREDIT_ROLE_SPEND tier for both parse paths, the same one PARSER_LLM bills to.
        role="parser",
        # Why: redundant since ft 0.2.92 defaults it to None, kept as a pin; see docs/value_extraction.md "The LLM salvage rung: design notes".
        temperature=None,
        max_tokens=32_000,
        stream=False,
        timeout=timeout,
        allowed_tries=1,
        reasoning={"effort": "low"},
        response_format=response_format_model,
        extra_body={"provider": {"require_parameters": True}},
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def parse_structured[T](
    text: str,
    output_type: type[T],
    parser_llm: GeneralLlm,
    *,
    prompt_notes: str = "",
) -> T:
    """Parse text into a pydantic model using strict json_schema, falling back to structure_output.

    Parameters
    ----------
    text:
        The forecaster reasoning to extract structured data from.
    output_type:
        The target pydantic BaseModel (or list[BaseModel] generic).
    parser_llm:
        The parser LLM instance (used only on the fallback path via structure_output).
    prompt_notes:
        Additional extraction instructions (e.g. build_parse_notes for numeric).
    """
    # Why: response_format needs a single BaseModel, so a list[X] output type is parsed through its wrapper.
    wrapper = _get_wrapper_type(output_type)
    schema_model: type[BaseModel] = output_type if wrapper is None else wrapper[0]  # type: ignore[assignment]

    # --- Primary path: constrained json_schema, inside what the forecaster's deadline leaves ---
    budget = _constrained_budget(parser_llm)
    if budget is None:
        logger.info("Constrained parse skipped: too little time left before the deadline; using structure_output")
    else:
        parsed_value = await _constrained_parse(
            text, schema_model, wrapper=wrapper, parser_llm=parser_llm, prompt_notes=prompt_notes, budget=budget
        )
        if parsed_value is not _NO_PARSE:
            return parsed_value  # type: ignore[return-value]

    # --- Fallback path: today's exact behavior ---
    return await structure_output(
        text_to_structure=text,
        output_type=output_type,
        model=parser_llm,
        additional_instructions=prompt_notes or None,
    )


_NO_PARSE = object()


async def _constrained_parse(
    text: str,
    schema_model: type[BaseModel],
    *,
    wrapper: tuple[type[BaseModel], str] | None,
    parser_llm: GeneralLlm,
    prompt_notes: str,
    budget: float,
) -> object:
    """The constrained json_schema parse inside ``budget`` seconds, or ``_NO_PARSE`` on any failure."""
    try:
        constrained_llm = _build_constrained_llm(schema_model, parser_llm.model, timeout=budget)

        # Why: constrained decoding enforces the schema, so the prompt carries only the text and the notes.
        prompt_parts = [
            "Extract the structured data from the text below.",
        ]
        if prompt_notes:
            prompt_parts.append(f"\nInstructions: {prompt_notes}")
        prompt_parts.append(f"\n\nText:\n{text}")
        prompt = "\n".join(prompt_parts)

        raw_response = await asyncio.wait_for(constrained_llm.invoke(prompt), timeout=budget)
        parsed = schema_model.model_validate_json(raw_response)
        if wrapper is None:
            return parsed
        _, list_field = wrapper
        return getattr(parsed, list_field)

    # Why: constrained decoding is an optimization, so ANY failure degrades to the fallback below.
    except Exception as exc:  # noqa: BLE001  # HARNESS-SCAN-EXEMPT-broad-except  # intentional: catch-all → graceful fallback
        logger.info(
            "Constrained parse failed (%s: %s); falling back to structure_output",
            type(exc).__name__,
            str(exc)[:200],
        )
    return _NO_PARSE
