"""``FreeSupportLlm``: a 429 from a free support model retries once on the next listed free model of its kind.

``gemma-4-31b-it:free`` answered "temporarily rate-limited upstream" on most support calls on 2026-12-14;
the roles' own transient retry re-asks the same model and meets the same limit. Every call is patched at
``GeneralLlm.invoke``; no test reaches the network.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import httpx
import litellm.exceptions
import pytest
from forecasting_tools import GeneralLlm

from metaculus_bot import fallback_openrouter, free_roster
from metaculus_bot.constants import (
    FREE_TIER_STRUCTURED_SUPPORT_MODEL,
    FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
    FREE_TIER_SUPPORT_MODEL,
    FREE_TIER_SUPPORT_MODEL_FALLBACKS,
    OPENROUTER_API_KEY_ENV,
    SUPPORT_MODEL_ROUTE_ENV,
)
from metaculus_bot.credit_telemetry import ROLE_METADATA_KEY
from metaculus_bot.fallback_openrouter import FreeSupportLlm, build_free_support_llm, build_llm_with_openrouter_fallback
from metaculus_bot.free_roster import FreeRole, check_free_roster

_FILLER = frozenset(f"vendor{i}/model-{i}" for i in range(200))


def _rate_limited(model: str) -> litellm.exceptions.RateLimitError:
    return litellm.exceptions.RateLimitError(
        message=f'OpenrouterException - {{"error":{{"code":429,"metadata":{{"raw":"{model} is temporarily rate-limited upstream"}}}}}}',
        llm_provider="openrouter",
        model=model,
    )


def _not_found(model: str) -> litellm.exceptions.NotFoundError:
    return litellm.exceptions.NotFoundError(
        message="No endpoints found that can handle the requested parameters", llm_provider="openrouter", model=model
    )


@pytest.fixture(autouse=True)
def _free_route(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(SUPPORT_MODEL_ROUTE_ENV, "free")
    monkeypatch.setenv(OPENROUTER_API_KEY_ENV, "personal-test-key")
    free_roster.reset_free_roster_swaps()
    yield
    free_roster.reset_free_roster_swaps()


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch every GeneralLlm.invoke: ``script[model]`` is an exception to raise or a string to return."""
    state: dict[str, Any] = {"seen": [], "script": {}}

    async def fake_invoke(self: GeneralLlm, prompt: Any, system_prompt: str | None = None) -> str:
        state["seen"].append((self.model, self.litellm_kwargs["metadata"][ROLE_METADATA_KEY], prompt, system_prompt))
        outcome = state["script"].get(self.model, f"answer from {self.model}")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(GeneralLlm, "invoke", fake_invoke)
    return state


async def test_a_429_retries_once_on_the_next_support_model(
    calls: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    llm = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="market_query_author", timeout=45)
    calls["script"][FREE_TIER_SUPPORT_MODEL] = _rate_limited(FREE_TIER_SUPPORT_MODEL)
    with caplog.at_level(logging.WARNING, logger="metaculus_bot.fallback_openrouter"):
        answer = await llm.invoke("the prompt", system_prompt="sys")
    stand_in = FREE_TIER_SUPPORT_MODEL_FALLBACKS[0]
    assert answer == f"answer from {stand_in}"
    assert calls["seen"] == [
        (FREE_TIER_SUPPORT_MODEL, "market_query_author", "the prompt", "sys"),
        (stand_in, "market_query_author", "the prompt", "sys"),
    ], "the stand-in gets the same prompt and books under the same role"
    assert stand_in.endswith(":free")
    assert [r.getMessage() for r in caplog.records if r.name == "metaculus_bot.fallback_openrouter"] == [
        f"FREE_SUPPORT_RETRY: role=market_query_author from={FREE_TIER_SUPPORT_MODEL} to={stand_in} reason=429"
    ]


async def test_the_stand_in_keeps_the_roles_wall_and_request_options(calls: dict[str, Any]) -> None:
    llm = build_free_support_llm("market_ranker", structured=False, timeout=33, extra_body={"provider": {"sort": "x"}})
    assert isinstance(llm, FreeSupportLlm)
    alternate = llm._alternate_llm
    assert alternate is not None
    assert alternate.model == FREE_TIER_SUPPORT_MODEL_FALLBACKS[0]
    assert alternate.litellm_kwargs["timeout"] == 33
    assert alternate.litellm_kwargs["extra_body"] == {"provider": {"sort": "x"}}


async def test_a_second_429_is_raised_not_retried_again(calls: dict[str, Any]) -> None:
    """Once: the role's own fail-soft path takes it from there, inside its own wall."""
    stand_in = FREE_TIER_SUPPORT_MODEL_FALLBACKS[0]
    calls["script"][FREE_TIER_SUPPORT_MODEL] = _rate_limited(FREE_TIER_SUPPORT_MODEL)
    calls["script"][stand_in] = _rate_limited(stand_in)
    llm = build_free_support_llm("financial_classifier", structured=False)
    with pytest.raises(litellm.exceptions.RateLimitError):
        await llm.invoke("p")
    assert [model for model, *_ in calls["seen"]] == [FREE_TIER_SUPPORT_MODEL, stand_in]


@pytest.mark.parametrize(
    "error",
    [
        _not_found(FREE_TIER_SUPPORT_MODEL),
        litellm.exceptions.Timeout(message="slow", model=FREE_TIER_SUPPORT_MODEL, llm_provider="openrouter"),
        TimeoutError("wall"),
        httpx.ConnectError("down"),
    ],
)
async def test_any_other_failure_propagates_without_a_retry(calls: dict[str, Any], error: Exception) -> None:
    calls["script"][FREE_TIER_SUPPORT_MODEL] = error
    llm = build_free_support_llm("summarizer", structured=False)
    with pytest.raises(type(error)):
        await llm.invoke("p")
    assert [model for model, *_ in calls["seen"]] == [FREE_TIER_SUPPORT_MODEL]


async def test_a_429_with_no_listed_stand_in_raises(calls: dict[str, Any]) -> None:
    """The run-start check read the list and none of the fallbacks is on it: no retry onto a delisted model."""
    role = FreeRole("support", [FREE_TIER_SUPPORT_MODEL], FREE_TIER_SUPPORT_MODEL_FALLBACKS)
    check_free_roster([role], fetch=lambda: _FILLER | {FREE_TIER_SUPPORT_MODEL.removeprefix("openrouter/")})
    llm = build_free_support_llm("market_ranker", structured=False)
    assert isinstance(llm, FreeSupportLlm)
    assert llm.alternate_model is None
    calls["script"][FREE_TIER_SUPPORT_MODEL] = _rate_limited(FREE_TIER_SUPPORT_MODEL)
    with pytest.raises(litellm.exceptions.RateLimitError):
        await llm.invoke("p")
    assert len(calls["seen"]) == 1


async def test_the_stand_in_skips_a_fallback_the_list_no_longer_carries(calls: dict[str, Any]) -> None:
    gone, live = FREE_TIER_SUPPORT_MODEL_FALLBACKS[0], FREE_TIER_SUPPORT_MODEL_FALLBACKS[1]
    role = FreeRole("support", [FREE_TIER_SUPPORT_MODEL], FREE_TIER_SUPPORT_MODEL_FALLBACKS)
    listed = _FILLER | {slug.removeprefix("openrouter/") for slug in (FREE_TIER_SUPPORT_MODEL, live)}
    check_free_roster([role], fetch=lambda: listed)
    calls["script"][FREE_TIER_SUPPORT_MODEL] = _rate_limited(FREE_TIER_SUPPORT_MODEL)
    assert await build_free_support_llm("parser", structured=False).invoke("p") == f"answer from {live}"
    assert gone not in [model for model, *_ in calls["seen"]]


async def test_a_structured_role_retries_only_on_a_structured_model(
    calls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stand-in without structured_outputs would 404 the same way the plain support model does."""
    capable = "openrouter/vendor/schema-capable:free"
    monkeypatch.setattr(fallback_openrouter, "FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS", (capable,))
    calls["script"][FREE_TIER_STRUCTURED_SUPPORT_MODEL] = _rate_limited(FREE_TIER_STRUCTURED_SUPPORT_MODEL)
    llm = build_free_support_llm("page_digest_extractor", structured=True)
    assert await llm.invoke("p") == f"answer from {capable}"
    assert [model for model, *_ in calls["seen"]] == [FREE_TIER_STRUCTURED_SUPPORT_MODEL, capable]


async def test_a_structured_429_with_no_stand_in_raises_at_once(calls: dict[str, Any]) -> None:
    calls["script"][FREE_TIER_STRUCTURED_SUPPORT_MODEL] = _rate_limited(FREE_TIER_STRUCTURED_SUPPORT_MODEL)
    llm = build_free_support_llm("page_digest_extractor", structured=True)
    with pytest.raises(litellm.exceptions.RateLimitError):
        await llm.invoke("p")
    assert len(calls["seen"]) == 1


def test_every_support_slug_and_stand_in_is_free() -> None:
    """Free only: no stand-in may ever be a paid slug."""
    for slug in (
        FREE_TIER_SUPPORT_MODEL,
        *FREE_TIER_SUPPORT_MODEL_FALLBACKS,
        FREE_TIER_STRUCTURED_SUPPORT_MODEL,
        *FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
    ):
        assert slug.startswith("openrouter/"), slug
        assert slug.endswith(":free"), slug
