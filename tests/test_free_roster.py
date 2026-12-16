"""The run-start free-roster check (``metaculus_bot.free_roster``) and its wiring into the LLM builders.

The model list is injected (``fetch=``) everywhere except the one test of ``fetch_served_model_ids``,
which patches ``httpx.get``; no test reaches the network. Each swap test fails if the check is taken
out: without it the delisted slug is what the rebuilt roster runs.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator

import httpx
import pytest
from forecasting_tools import GeneralLlm

from metaculus_bot import free_roster, llm_configs
from metaculus_bot.constants import (
    FORECASTER_FREE_TIER_ENABLED_ENV,
    FREE_ROSTER_MIN_FREE_IDS,
    FREE_ROSTER_MIN_LISTED_IDS,
    FREE_ROUTABLE_SUPPORT_ROLES,
    FREE_SUPPORT_STAND_IN_MAY_SHARE_A_SLOT,
    FREE_TIER_FORECASTER_MODELS,
    FREE_TIER_STANDBY_FORECASTER_MODEL,
    FREE_TIER_STRUCTURED_SUPPORT_MODEL,
    FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
    FREE_TIER_SUPPORT_MODEL,
    FREE_TIER_SUPPORT_MODEL_FALLBACKS,
    OPENROUTER_MODELS_URL,
    SUPPORT_MODEL_ROUTE_ENV,
)
from metaculus_bot.fallback_openrouter import (
    FallbackOpenRouterLlm,
    FreeSupportLlm,
    NoFreeSupportModelError,
    UnavailableFreeSupportLlm,
    build_free_support_llm,
    build_llm_with_openrouter_fallback,
)
from metaculus_bot.free_roster import FreeRole, check_free_roster, next_listed_free, plan_swaps, resolve_free_slug
from metaculus_bot.research import page_digest

_CONFIGURED = [model for model, _ in llm_configs._FREE_TIER_FORECASTER_SLOTS]
_FALLBACKS = list(llm_configs._FREE_TIER_FORECASTER_FALLBACKS)


# Unrelated ids padding every injected list past FREE_ROSTER_MIN_LISTED_IDS, as the real one is (468 ids).
_FILLER = frozenset(f"vendor{i}/model-{i}" for i in range(FREE_ROSTER_MIN_LISTED_IDS + 50))


def _listed(*slugs: str) -> frozenset[str]:
    return _FILLER | frozenset(slug.removeprefix("openrouter/") for slug in slugs)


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


def test_the_slot_that_timed_out_in_the_probe_is_no_fallback_and_glm_is_last() -> None:
    """The 2026-12-16 probe (docs/roster_history.md): flint-v1.1 ran into the 300 s wall 10 times of 10, glm-5.3
    answered only 429, and nemotron-3-nano-omni landed 10 of 10."""
    assert not any("flint" in slug for slug in _FALLBACKS + list(FREE_TIER_SUPPORT_MODEL_FALLBACKS))
    assert _FALLBACKS[0] == "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    assert _FALLBACKS[-1] == "openrouter/z-ai/glm-5.3:free"
    assert FREE_TIER_SUPPORT_MODEL_FALLBACKS[-1] == "openrouter/z-ai/glm-5.3:free"


def test_no_list_names_the_withdrawn_model() -> None:
    """muse-ember-1.1:free left the public list on 2026-12-16: a dead slug left configured swaps on every run, and
    the swap line then says nothing new when the next one dies."""
    configured = {
        *_CONFIGURED,
        *_FALLBACKS,
        FREE_TIER_STANDBY_FORECASTER_MODEL,
        FREE_TIER_SUPPORT_MODEL,
        *FREE_TIER_SUPPORT_MODEL_FALLBACKS,
        FREE_TIER_STRUCTURED_SUPPORT_MODEL,
    }
    assert not any("muse-ember" in slug for slug in configured)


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
        role = FreeRole("forecaster", ["openrouter/a/keep:free", "openrouter/a/dead:free"], ["openrouter/b/live:free"])
        with caplog.at_level(logging.INFO, logger="metaculus_bot.free_roster"):
            swaps = check_free_roster([role], fetch=lambda: _listed("openrouter/a/keep:free", "openrouter/b/live:free"))
        assert [s.replacement for s in swaps] == ["openrouter/b/live:free"]
        assert resolve_free_slug("openrouter/a/dead:free", role="forecaster") == "openrouter/b/live:free"
        assert resolve_free_slug("openrouter/a/dead:free", role="support") == "openrouter/a/dead:free", (
            "a swap heals the role that checked it, not another role on the same slug"
        )
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == [
            "FREE_ROSTER_SWAP: role=forecaster configured=openrouter/a/dead:free replacement=openrouter/b/live:free"
        ]
        assert any(r.getMessage().startswith("FREE_ROSTER_CHECK: status=ok") for r in caplog.records)

    @pytest.mark.parametrize(
        "error",
        # RuntimeError stands for anything else: a read failure of any kind keeps the roster, never ends the run.
        [httpx.ConnectError("down"), ValueError("empty"), KeyError("data"), RuntimeError("anything")],
    )
    def test_an_unreadable_list_changes_nothing(self, caplog: pytest.LogCaptureFixture, error: Exception) -> None:
        def fetch() -> frozenset[str]:
            raise error

        role = FreeRole("forecaster", ["openrouter/a/x:free"], ["openrouter/b/y:free"])
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.free_roster"):
            assert check_free_roster([role], fetch=fetch) == []
        assert resolve_free_slug("openrouter/a/x:free", role="forecaster") == "openrouter/a/x:free"
        assert [r.getMessage() for r in caplog.records] == [
            f"FREE_ROSTER_CHECK: status=unavailable error={type(error).__name__}"
        ]

    def test_a_hung_list_read_is_cut_at_the_wall_clock(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """httpx's timeout is per read: a trickling body or a stuck DNS lookup passes it. The wall does not."""
        monkeypatch.setattr(free_roster, "FREE_ROSTER_LIST_WALL_S", 0.2)
        release = threading.Event()

        def hung() -> frozenset[str]:
            release.wait(10)
            return _listed("openrouter/b/live:free")

        role = FreeRole("forecaster", ["openrouter/a/dead:free"], ["openrouter/b/live:free"])
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.free_roster"):
            assert check_free_roster([role], fetch=hung) == []
        release.set()
        assert time.monotonic() - started < 2
        assert [r.getMessage() for r in caplog.records] == ["FREE_ROSTER_CHECK: status=unavailable error=TimeoutError"]

    @pytest.mark.parametrize(
        ("listed", "why"),
        [
            (frozenset({"z-ai/glm-5.3:free", "nvidia/nemotron-3.5-lightning:free"}), "too short to be OpenRouter's"),
            (_FILLER | {_FALLBACKS[0].removeprefix("openrouter/")}, "long, but carries none of the configured slugs"),
            (
                _FILLER | {f"vendor/free-{i}:free" for i in range(FREE_ROSTER_MIN_FREE_IDS - 1)},
                "long, none of ours, and one free id short of the free floor",
            ),
            (
                frozenset(sorted(_FILLER)[: FREE_ROSTER_MIN_LISTED_IDS - 1])
                | {_CONFIGURED[0].removeprefix("openrouter/")},
                "exactly the floor, configured slug and all: not more than it",
            ),
        ],
    )
    def test_an_implausible_list_swaps_nothing(
        self, caplog: pytest.LogCaptureFixture, listed: frozenset[str], why: str
    ) -> None:
        """A partial answer would trade every working slot for a fallback known to be worse."""
        roles = [FreeRole("forecaster", _CONFIGURED, _FALLBACKS)]
        with caplog.at_level(logging.WARNING, logger="metaculus_bot.free_roster"):
            assert check_free_roster(roles, fetch=lambda: listed) == [], why
        assert all(resolve_free_slug(slug, role="forecaster") == slug for slug in _CONFIGURED)
        (message,) = [r.getMessage() for r in caplog.records]
        assert message == f"FREE_ROSTER_CHECK: status=implausible listed={len(listed)} checked=3 swaps=0"

    def test_a_list_just_over_the_floor_with_one_configured_slug_is_trusted(self) -> None:
        listed = frozenset(list(_FILLER)[:FREE_ROSTER_MIN_LISTED_IDS]) | {_CONFIGURED[0].removeprefix("openrouter/")}
        assert len(listed) == FREE_ROSTER_MIN_LISTED_IDS + 1
        roles = [FreeRole("forecaster", _CONFIGURED[:2], _FALLBACKS)]
        assert [s.configured for s in check_free_roster(roles, fetch=lambda: listed)] == [_CONFIGURED[1]]

    def test_a_long_list_with_enough_free_ids_heals_even_when_every_configured_slug_is_gone(self) -> None:
        """All configured slugs delisted at once is exactly when healing matters: the guard must not freeze it."""
        others = [f"openrouter/vendor/free-{i}:free" for i in range(FREE_ROSTER_MIN_FREE_IDS - len(_FALLBACKS))]
        listed = _listed(*_FALLBACKS, *others)
        assert sum(1 for model_id in listed if model_id.endswith(":free")) == FREE_ROSTER_MIN_FREE_IDS
        roles = [FreeRole("forecaster", _CONFIGURED, _FALLBACKS)]
        swaps = check_free_roster(roles, fetch=lambda: listed)
        assert [s.configured for s in swaps] == _CONFIGURED
        assert [resolve_free_slug(slug, role="forecaster") for slug in _CONFIGURED[:2]] == _FALLBACKS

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
        assert list(roles["structured_support"].configured) == [FREE_TIER_STRUCTURED_SUPPORT_MODEL]
        assert list(roles["structured_support"].fallbacks) == list(FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS)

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
        # Not the first fallback: lightning is a forecaster slot, and no role's own model moves onto one.
        stand_in = FREE_TIER_SUPPORT_MODEL_FALLBACKS[1]
        run_llms = llm_configs.build_free_tier_run_llms()
        assert run_llms["parser"].model == stand_in
        assert run_llms["summarizer"].model == stand_in
        ranker = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="market_ranker")
        assert isinstance(ranker, FreeSupportLlm)
        assert not isinstance(ranker, FallbackOpenRouterLlm)
        assert ranker.model == stand_in

    def test_the_page_digest_runs_on_the_structured_model(
        self, free_mode: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The digest's strict schema 404s on every gemma endpoint (2026-12-14): it must not run there."""
        # conftest stubs the digest's builder offline; this test reads the real one it builds with.
        monkeypatch.setattr(page_digest, "build_llm_with_openrouter_fallback", build_llm_with_openrouter_fallback)
        extractor = page_digest._build_extractor()
        assert isinstance(extractor, FreeSupportLlm)
        assert extractor.model == FREE_TIER_STRUCTURED_SUPPORT_MODEL

    def test_a_delisted_schema_model_heals_onto_its_own_kind(
        self, free_mode: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No structured stand-in qualifies today; given one, the schema kind heals from its own list only."""
        monkeypatch.setattr(page_digest, "build_llm_with_openrouter_fallback", build_llm_with_openrouter_fallback)
        capable = "openrouter/vendor/schema-capable:free"
        monkeypatch.setattr(llm_configs, "FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS", (capable,))
        every = {*FREE_TIER_FORECASTER_MODELS, FREE_TIER_SUPPORT_MODEL, *FREE_TIER_SUPPORT_MODEL_FALLBACKS, capable}
        listed = _listed(*(every - {FREE_TIER_STRUCTURED_SUPPORT_MODEL}))  # glm-5.3 is a plain fallback too
        swaps = check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: listed)
        assert ("structured_support", capable) in {(s.role, s.replacement) for s in swaps}
        assert page_digest._build_extractor().model == capable
        ranker = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="market_ranker")
        assert ranker.model == FREE_TIER_SUPPORT_MODEL, "the plain kind saw no swap"

    def test_a_schema_role_never_falls_to_a_plain_support_model(self, free_mode: None) -> None:
        schema = {"type": "json_schema", "json_schema": {"name": "x", "strict": True, "schema": {}}}
        analyzer = build_llm_with_openrouter_fallback(
            "openrouter/openai/gpt-6-sol", role="gap_fill_analyzer", response_format=schema
        )
        plain = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="market_ranker")
        assert isinstance(analyzer, FreeSupportLlm)
        assert analyzer.model == FREE_TIER_STRUCTURED_SUPPORT_MODEL
        assert analyzer.alternate_model is None, "no structured-capable stand-in outside the forecaster slots"
        assert isinstance(plain, FreeSupportLlm)
        assert plain.model == FREE_TIER_SUPPORT_MODEL
        assert plain.alternate_model == FREE_TIER_SUPPORT_MODEL_FALLBACKS[1], "the first is a forecaster slot"


_SCHEMA = {"type": "json_schema", "json_schema": {"name": "x", "strict": True, "schema": {}}}


def _every_support_llm() -> list[GeneralLlm]:
    """Every free-routed support role as it is built right now, plain and with a strict schema."""
    built: list[GeneralLlm] = [llm_configs._build_parser_llm()]
    for role in sorted(FREE_ROUTABLE_SUPPORT_ROLES):
        built.append(build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role=role))
        built.append(
            build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role=role, response_format=_SCHEMA)
        )
    return built


_LIGHTNING = "openrouter/nvidia/nemotron-3.5-lightning:free"


class TestTwoLightRolesKeepLightningAsTheirStandIn:
    """Queue 8: lightning took the slot of muse-ember, delisted 2026-12-16. The parser and the financial
    classifier keep lightning as their 429 stand-in (5/5 and 32/32 on it); every other role keeps the rule."""

    def test_the_exemption_is_exactly_two_roles_on_lightning(self) -> None:
        assert {
            "parser": frozenset({_LIGHTNING}),
            "financial_classifier": frozenset({_LIGHTNING}),
        } == FREE_SUPPORT_STAND_IN_MAY_SHARE_A_SLOT
        assert FREE_TIER_SUPPORT_MODEL_FALLBACKS[0] == _LIGHTNING
        assert set(FREE_SUPPORT_STAND_IN_MAY_SHARE_A_SLOT) <= FREE_ROUTABLE_SUPPORT_ROLES

    @staticmethod
    def _fully_listed(*gone: str) -> frozenset[str]:
        """The run-start check with every configured slug listed but ``gone``; returns the live slots."""
        every = {*FREE_TIER_FORECASTER_MODELS, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL, *FREE_TIER_SUPPORT_MODEL_FALLBACKS}
        listed = _listed(*((every | {FREE_TIER_STRUCTURED_SUPPORT_MODEL}) - set(gone)))
        check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: listed)
        live = frozenset(llm.model for llm in llm_configs.build_free_tier_run_llms()["forecasters"])
        assert len(live) == 3
        return live

    def test_the_parser_and_the_classifier_stand_in_on_lightning(self, free_mode: None) -> None:
        live = self._fully_listed()
        parser = llm_configs._build_parser_llm()
        classifier = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="financial_classifier")
        for llm in (parser, classifier):
            assert isinstance(llm, FreeSupportLlm)
            assert llm.model == FREE_TIER_SUPPORT_MODEL  # its own model never moves onto a slot
            assert llm.model not in live
            assert llm.alternate_model == _LIGHTNING

    @pytest.mark.parametrize("role", ["parser", "financial_classifier"])
    def test_their_own_model_still_never_runs_on_the_slot(self, free_mode: None, role: str) -> None:
        """gemma-4-31b delisted as well: the support swap puts the role's own model on lightning, a slot, so it
        moves on to gemma-4-26b; only the stand-in may be lightning."""
        assert _LIGHTNING in self._fully_listed(FREE_TIER_SUPPORT_MODEL)
        llm = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role=role)
        assert isinstance(llm, FreeSupportLlm)
        assert llm.model == "openrouter/google/gemma-4-26b-a4b-it:free"
        assert llm.alternate_model == _LIGHTNING

    @pytest.mark.parametrize("role", sorted(FREE_ROUTABLE_SUPPORT_ROLES - {"parser", "financial_classifier"}))
    def test_every_other_role_keeps_off_the_slot(self, free_mode: None, role: str) -> None:
        live = self._fully_listed()
        llm = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role=role)
        assert isinstance(llm, FreeSupportLlm)
        assert llm.alternate_model not in live
        assert llm.alternate_model == "openrouter/google/gemma-4-26b-a4b-it:free"

    @pytest.mark.parametrize("role", ["parser", "financial_classifier"])
    def test_their_schema_kind_is_untouched(self, free_mode: None, role: str) -> None:
        live = self._fully_listed()
        llm = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role=role, response_format=_SCHEMA)
        assert isinstance(llm, FreeSupportLlm)
        assert llm.model == FREE_TIER_STRUCTURED_SUPPORT_MODEL
        assert llm.alternate_model is None
        assert llm.model not in live

    @pytest.mark.parametrize("role", ["parser", "financial_classifier"])
    def test_the_shared_stand_in_gets_one_try(self, free_mode: None, role: str) -> None:
        """Three outer tries of three tries each put 9 requests of one failed parse on the forecaster's slug."""
        self._fully_listed()
        llm = build_free_support_llm(role, structured=False, allowed_tries=3)
        assert isinstance(llm, FreeSupportLlm)
        assert llm.alternate_model == _LIGHTNING
        assert llm._alternate_llm is not None
        assert llm._alternate_llm.allowed_tries == 1
        assert llm.allowed_tries == 3, "its own model is no slot and keeps its tries"

    def test_a_stand_in_on_no_slot_keeps_its_tries(self, free_mode: None) -> None:
        self._fully_listed()
        llm = build_free_support_llm("market_ranker", structured=False, allowed_tries=3)
        assert isinstance(llm, FreeSupportLlm)
        assert llm._alternate_llm is not None
        assert llm._alternate_llm.allowed_tries == 3


class TestSupportNeverOnAForecasterSlot:
    """Review of 5438c41: helper traffic on a forecaster's slug spends the rate limit the forecasters need."""

    def test_only_the_shared_stand_in_is_both_a_support_slug_and_a_slot(self) -> None:
        """The builders keep roles off the slots; the lists overlap only where the exemption names the slug."""
        support = {
            FREE_TIER_SUPPORT_MODEL,
            *FREE_TIER_SUPPORT_MODEL_FALLBACKS,
            FREE_TIER_STRUCTURED_SUPPORT_MODEL,
            *FREE_TIER_STRUCTURED_SUPPORT_MODEL_FALLBACKS,
        }
        assert support & set(FREE_TIER_FORECASTER_MODELS) == {_LIGHTNING}
        assert FREE_TIER_STANDBY_FORECASTER_MODEL not in support
        assert [model for model, _ in llm_configs._FREE_TIER_FORECASTER_SLOTS] == list(FREE_TIER_FORECASTER_MODELS)

    @pytest.mark.parametrize(
        "delisted",
        [
            pytest.param((), id="nothing-swapped"),
            pytest.param((FREE_TIER_FORECASTER_MODELS[0],), id="forecaster-onto-nano-omni"),
            pytest.param(
                (FREE_TIER_FORECASTER_MODELS[0], FREE_TIER_FORECASTER_MODELS[1], _FALLBACKS[0]),
                id="forecaster-onto-glm",
            ),
            pytest.param(
                (
                    FREE_TIER_FORECASTER_MODELS[0],
                    FREE_TIER_FORECASTER_MODELS[1],
                    _FALLBACKS[0],
                    "openrouter/google/gemma-4-26b-a4b-it:free",
                ),
                id="forecaster-onto-glm-and-glm-the-only-plain-stand-in-left",
            ),
        ],
    )
    def test_no_built_support_llm_or_stand_in_runs_on_a_live_forecaster(
        self, free_mode: None, delisted: tuple[str, ...]
    ) -> None:
        every = {*FREE_TIER_FORECASTER_MODELS, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL, *FREE_TIER_SUPPORT_MODEL_FALLBACKS}
        listed = _listed(*(slug for slug in every | {FREE_TIER_STRUCTURED_SUPPORT_MODEL} if slug not in delisted))
        check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: listed)
        live = {llm.model for llm in llm_configs.build_free_tier_run_llms()["forecasters"]}
        assert len(live) == 3
        for llm in _every_support_llm():
            if isinstance(llm, UnavailableFreeSupportLlm):
                continue
            assert isinstance(llm, FreeSupportLlm)
            assert llm.model not in live, llm.model
            exempt = FREE_SUPPORT_STAND_IN_MAY_SHARE_A_SLOT.get(llm._role, frozenset())
            assert llm.alternate_model not in live - exempt, (llm._role, llm.alternate_model)

    @pytest.mark.asyncio
    async def test_a_schema_role_whose_model_a_forecaster_took_fails_soft_at_once(
        self, free_mode: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two slots and the first fallback delisted: a forecaster heals onto glm-5.3, so the schema roles lose it."""
        delisted = {FREE_TIER_FORECASTER_MODELS[0], FREE_TIER_FORECASTER_MODELS[1], _FALLBACKS[0]}
        every = {*FREE_TIER_FORECASTER_MODELS, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL, *FREE_TIER_SUPPORT_MODEL_FALLBACKS}
        check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: _listed(*(every - delisted)))
        assert FREE_TIER_STRUCTURED_SUPPORT_MODEL in {
            llm.model for llm in llm_configs.build_free_tier_run_llms()["forecasters"]
        }

        async def no_network(*_: object, **__: object) -> str:
            raise AssertionError("an unavailable role makes no request")

        monkeypatch.setattr(GeneralLlm, "invoke", no_network)
        llm = build_llm_with_openrouter_fallback(
            "openrouter/openai/gpt-6-sol", role="gap_fill_analyzer", response_format=_SCHEMA
        )
        assert isinstance(llm, UnavailableFreeSupportLlm)
        with pytest.raises(NoFreeSupportModelError):
            await llm.invoke("p")
        # The page digest's own fail-soft catches it: an openai.APIError, the old 404's shape.
        assert isinstance(
            NoFreeSupportModelError(message="m", model="x", llm_provider="openrouter"),
            page_digest._EXPECTED_CALL_FAILURES,
        )

    def test_forecaster_and_schema_roles_heal_independently(self, free_mode: None) -> None:
        """One forecaster slot and the schema model delisted at once: each role heals from its own list only."""
        dead_slot = FREE_TIER_FORECASTER_MODELS[0]
        every = {*FREE_TIER_FORECASTER_MODELS, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL, *FREE_TIER_SUPPORT_MODEL_FALLBACKS}
        listed = _listed(*(every - {dead_slot, FREE_TIER_STRUCTURED_SUPPORT_MODEL}))
        swaps = {
            (s.role, s.configured): s.replacement
            for s in check_free_roster(llm_configs.free_roster_roles(), fetch=lambda: listed)
        }
        assert swaps[("forecaster", dead_slot)] == _FALLBACKS[0]
        assert swaps[("structured_support", FREE_TIER_STRUCTURED_SUPPORT_MODEL)] is None, "no structured stand-in"
        assert resolve_free_slug(dead_slot, role="forecaster") == _FALLBACKS[0]
        assert resolve_free_slug(dead_slot, role="structured_support") == dead_slot
        assert (
            resolve_free_slug(FREE_TIER_STRUCTURED_SUPPORT_MODEL, role="forecaster")
            == FREE_TIER_STRUCTURED_SUPPORT_MODEL
        )
        assert [llm.model for llm in llm_configs.build_free_tier_run_llms()["forecasters"]] == [
            _FALLBACKS[0],
            *FREE_TIER_FORECASTER_MODELS[1:],
        ]
        plain = build_llm_with_openrouter_fallback("openrouter/openai/gpt-6-luna", role="market_ranker")
        assert isinstance(plain, FreeSupportLlm)
        assert plain.model == FREE_TIER_SUPPORT_MODEL, "the plain support role saw no swap"
        assert plain.alternate_model != _FALLBACKS[0], "nor takes the slug the forecaster healed onto"


class TestNextListedFree:
    def test_before_any_list_read_the_first_other_fallback_is_taken(self) -> None:
        assert next_listed_free("openrouter/a/x:free", ["openrouter/a/x:free", "openrouter/b/y:free"]) == (
            "openrouter/b/y:free"
        )

    def test_the_slug_in_use_is_never_its_own_stand_in(self) -> None:
        assert next_listed_free("openrouter/a/x:free", ["openrouter/a/x:free"]) is None

    def test_after_a_read_a_delisted_fallback_is_skipped(self) -> None:
        role = FreeRole("support", ["openrouter/a/x:free"], ["openrouter/b/gone:free", "openrouter/c/live:free"])
        check_free_roster([role], fetch=lambda: _listed("openrouter/a/x:free", "openrouter/c/live:free"))
        assert next_listed_free("openrouter/a/x:free", role.fallbacks) == "openrouter/c/live:free"

    def test_nothing_listed_is_none(self) -> None:
        role = FreeRole("support", ["openrouter/a/x:free"], ["openrouter/b/gone:free"])
        check_free_roster([role], fetch=lambda: _listed("openrouter/a/x:free"))
        assert next_listed_free("openrouter/a/x:free", role.fallbacks) is None
