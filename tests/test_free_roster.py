"""The run-start free-roster check (``metaculus_bot.free_roster``) and its wiring into the LLM builders.

The model list is injected (``fetch=``) everywhere except the one test of ``fetch_served_model_ids``,
which patches ``httpx.get``; no test reaches the network. Each swap test fails if the check is taken
out: without it the delisted slug is what the rebuilt roster runs.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import httpx
import pytest
from forecasting_tools import GeneralLlm

from metaculus_bot import free_roster, llm_configs
from metaculus_bot.constants import (
    FORECASTER_FREE_TIER_ENABLED_ENV,
    FREE_TIER_SUPPORT_MODEL,
    FREE_TIER_SUPPORT_MODEL_FALLBACKS,
    OPENROUTER_MODELS_URL,
    SUPPORT_MODEL_ROUTE_ENV,
)
from metaculus_bot.fallback_openrouter import build_llm_with_openrouter_fallback
from metaculus_bot.free_roster import FreeRole, check_free_roster, plan_swaps, resolve_free_slug

_CONFIGURED = [model for model, _ in llm_configs._FREE_TIER_FORECASTER_SLOTS]
_FALLBACKS = list(llm_configs._FREE_TIER_FORECASTER_FALLBACKS)


def _listed(*slugs: str) -> frozenset[str]:
    return frozenset(slug.removeprefix("openrouter/") for slug in slugs)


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


def test_the_roster_and_its_fallbacks_are_all_free_and_distinct() -> None:
    every = _CONFIGURED + _FALLBACKS
    assert all(slug.endswith(":free") for slug in every), every
    assert len(set(every)) == len(every), "a fallback that is already a slot can never stand in for one"
    assert all(slug.endswith(":free") for slug in FREE_TIER_SUPPORT_MODEL_FALLBACKS)
    assert FREE_TIER_SUPPORT_MODEL not in FREE_TIER_SUPPORT_MODEL_FALLBACKS


class TestPlanSwaps:
    def test_a_listed_roster_needs_no_swap(self) -> None:
        role = FreeRole("forecaster", ["openrouter/a/x:free", "openrouter/b/y:free"], ["openrouter/c/z:free"])
        assert plan_swaps(role, _listed("openrouter/a/x:free", "openrouter/b/y:free", "openrouter/c/z:free")) == []

    def test_a_delisted_slot_takes_the_first_listed_fallback(self) -> None:
        role = FreeRole(
            "forecaster",
            ["openrouter/a/x:free", "openrouter/b/dead:free"],
            ["openrouter/c/unlisted:free", "openrouter/d/next:free", "openrouter/e/later:free"],
        )
        swaps = plan_swaps(role, _listed("openrouter/a/x:free", "openrouter/d/next:free", "openrouter/e/later:free"))
        assert [(s.configured, s.replacement) for s in swaps] == [("openrouter/b/dead:free", "openrouter/d/next:free")]

    def test_two_dead_slots_never_take_the_same_stand_in_or_one_already_running(self) -> None:
        role = FreeRole(
            "forecaster",
            ["openrouter/a/live:free", "openrouter/b/dead:free", "openrouter/c/dead:free"],
            ["openrouter/a/live:free", "openrouter/d/one:free", "openrouter/e/two:free"],
        )
        swaps = plan_swaps(role, _listed("openrouter/a/live:free", "openrouter/d/one:free", "openrouter/e/two:free"))
        assert [s.replacement for s in swaps] == ["openrouter/d/one:free", "openrouter/e/two:free"]

    def test_no_listed_fallback_left_keeps_the_slot_and_says_none(self) -> None:
        role = FreeRole("support", ["openrouter/a/dead:free"], ["openrouter/b/gone:free"])
        (swap,) = plan_swaps(role, _listed("openrouter/z/other:free"))
        assert swap.replacement is None


class TestCheckFreeRoster:
    def test_a_swap_is_logged_as_the_alertable_marker_and_resolves(self, caplog: pytest.LogCaptureFixture) -> None:
        role = FreeRole("forecaster", ["openrouter/a/dead:free"], ["openrouter/b/live:free"])
        with caplog.at_level(logging.INFO, logger="metaculus_bot.free_roster"):
            swaps = check_free_roster([role], fetch=lambda: _listed("openrouter/b/live:free"))
        assert [s.replacement for s in swaps] == ["openrouter/b/live:free"]
        assert resolve_free_slug("openrouter/a/dead:free") == "openrouter/b/live:free"
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == [
            "FREE_ROSTER_SWAP: role=forecaster configured=openrouter/a/dead:free replacement=openrouter/b/live:free"
        ]
        assert any(r.getMessage().startswith("FREE_ROSTER_CHECK: status=ok") for r in caplog.records)

    @pytest.mark.parametrize(
        "error",
        [httpx.ConnectError("down"), ValueError("empty"), KeyError("data")],
    )
    def test_an_unreadable_list_changes_nothing(self, caplog: pytest.LogCaptureFixture, error: Exception) -> None:
        def fetch() -> frozenset[str]:
            raise error

        role = FreeRole("forecaster", ["openrouter/a/x:free"], ["openrouter/b/y:free"])
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.free_roster"):
            assert check_free_roster([role], fetch=fetch) == []
        assert resolve_free_slug("openrouter/a/x:free") == "openrouter/a/x:free"
        assert [r.getMessage() for r in caplog.records] == [
            f"FREE_ROSTER_CHECK: status=unavailable error={type(error).__name__}"
        ]

    def test_a_funded_run_reads_no_list(self) -> None:
        def fetch() -> frozenset[str]:
            raise AssertionError("no free role, so no list read")

        assert check_free_roster([], fetch=fetch) == []


def test_fetch_served_model_ids_reads_the_public_list_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    sent_kwargs: dict[str, object] = {}

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        seen["url"] = url
        sent_kwargs.update(kwargs)
        return httpx.Response(
            200, json={"data": [{"id": "z-ai/glm-5.3:free"}, {"id": "a/b"}]}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(free_roster.httpx, "get", fake_get)
    assert free_roster.fetch_served_model_ids() == frozenset({"z-ai/glm-5.3:free", "a/b"})
    assert seen["url"] == OPENROUTER_MODELS_URL
    assert "headers" not in sent_kwargs, "the list is public: no key is ever sent"


def test_an_empty_list_is_unreadable_not_a_reason_to_swap_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        free_roster.httpx,
        "get",
        lambda url, **_: httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url)),
    )
    with pytest.raises(ValueError, match="empty"):
        free_roster.fetch_served_model_ids()


class TestWiredIntoTheBuilders:
    def test_roles_cover_every_free_forecaster_and_the_support_slug_once(self, free_mode: None) -> None:
        roles = {role.role: role for role in llm_configs.free_roster_roles()}
        assert list(roles["forecaster"].configured) == _CONFIGURED
        assert list(roles["forecaster"].fallbacks) == _FALLBACKS
        assert list(roles["support"].configured) == [FREE_TIER_SUPPORT_MODEL]

    def test_a_paid_run_has_no_free_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(FORECASTER_FREE_TIER_ENABLED_ENV, "false")
        monkeypatch.setenv(SUPPORT_MODEL_ROUTE_ENV, "paid")
        assert llm_configs.free_roster_roles() == []

    def test_a_delisted_forecaster_is_rebuilt_as_its_stand_in(self, free_mode: None) -> None:
        dead = _CONFIGURED[1]
        listed = _listed(*[s for s in _CONFIGURED if s != dead], *_FALLBACKS, FREE_TIER_SUPPORT_MODEL)
        check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: listed)
        models = [llm.model for llm in llm_configs.build_free_tier_run_llms()["forecasters"]]
        assert dead not in models
        assert models == [_CONFIGURED[0], _FALLBACKS[0], _CONFIGURED[2]]
        assert len(models) == 3, "the median-of-three must survive a swap"

    def test_a_delisted_support_slug_moves_the_parser_and_every_call_time_role(self, free_mode: None) -> None:
        listed = _listed(*_CONFIGURED, *FREE_TIER_SUPPORT_MODEL_FALLBACKS)
        check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: listed)
        stand_in = FREE_TIER_SUPPORT_MODEL_FALLBACKS[0]
        run_llms = llm_configs.build_free_tier_run_llms()
        assert run_llms["parser"].model == stand_in
        assert run_llms["summarizer"].model == stand_in
        ranker = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="market_ranker")
        assert type(ranker) is GeneralLlm
        assert ranker.model == stand_in
