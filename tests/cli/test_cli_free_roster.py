"""``cli.main`` runs the free-roster list check before it builds the bot, and hands the bot the healed roster.

The unit tests in ``tests/test_free_roster.py`` prove the swap; only this one proves a real run gets it,
so it fails if the call in ``cli.main`` is removed or moved after the bot is built.

``cli`` binds ``FORECASTER_LLMS`` and ``PARSER_LLM`` at import, when the test process has the free-tier flag
off, so they hold the PAID roster. The fixture hands ``cli`` the free roster built under the flag, as a
free-tier process builds it at import; without that, "the singletons are untouched" would compare the
paid roster with itself and pass whatever the check did.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from metaculus_bot import cli, fallback_openrouter, free_roster, llm_configs
from metaculus_bot.constants import (
    FORECASTER_FREE_TIER_ENABLED_ENV,
    FREE_ROSTER_MIN_LISTED_IDS,
    FREE_TIER_STANDBY_FORECASTER_MODEL,
    FREE_TIER_SUPPORT_MODEL,
    SUPPORT_MODEL_ROUTE_ENV,
)
from tests.cli_test_helpers import _cli_main_test_mode, _forecaster_class

_CONFIGURED = [model for model, _ in llm_configs._FREE_TIER_FORECASTER_SLOTS]
_FALLBACKS = list(llm_configs._FREE_TIER_FORECASTER_FALLBACKS)
_LIGHTNING = "openrouter/nvidia/nemotron-3.5-lightning:free"
_FILLER = frozenset(f"vendor{i}/model-{i}" for i in range(FREE_ROSTER_MIN_LISTED_IDS + 50))


@pytest.fixture(autouse=True)
def free_singletons(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    monkeypatch.setenv(FORECASTER_FREE_TIER_ENABLED_ENV, "true")
    monkeypatch.setenv(SUPPORT_MODEL_ROUTE_ENV, "free")
    free_roster.reset_free_roster_swaps()
    singletons = {
        "FORECASTER_LLMS": llm_configs._build_forecaster_llms(),
        "PARSER_LLM": llm_configs._build_parser_llm(),
    }
    for name, value in singletons.items():
        monkeypatch.setattr(cli, name, value)
    yield singletons
    free_roster.reset_free_roster_swaps()


def _run_main(listed: frozenset[str]) -> dict:
    forecaster_class = _forecaster_class()
    with (
        _cli_main_test_mode(0, forecaster_class=forecaster_class),
        patch.object(free_roster, "fetch_served_model_ids", return_value=listed),
    ):
        cli_main = cli.main
        cli_main()
    return forecaster_class.call_args.kwargs["llms"]


def _ids(*slugs: str) -> frozenset[str]:
    return _FILLER | frozenset(slug.removeprefix("openrouter/") for slug in slugs)


def test_the_fixture_really_is_the_free_roster(free_singletons: dict[str, Any]) -> None:
    assert [llm.model for llm in free_singletons["FORECASTER_LLMS"]] == _CONFIGURED
    assert free_singletons["PARSER_LLM"].model == FREE_TIER_SUPPORT_MODEL


def test_a_delisted_slot_reaches_the_bot_as_its_stand_in() -> None:
    dead = _CONFIGURED[0]
    llms = _run_main(_ids(*_CONFIGURED[1:], *_FALLBACKS, FREE_TIER_SUPPORT_MODEL))
    models = [llm.model for llm in llms["forecasters"]]
    assert dead not in models
    assert models == [_FALLBACKS[0], *_CONFIGURED[1:]]


def test_a_delisted_parser_reaches_the_bot_as_its_stand_in() -> None:
    llms = _run_main(_ids(*_CONFIGURED, *llm_configs.FREE_TIER_SUPPORT_MODEL_FALLBACKS))
    # The second fallback: the first, lightning, is a forecaster slot.
    assert llms["parser"].model == llm_configs.FREE_TIER_SUPPORT_MODEL_FALLBACKS[1]
    assert [llm.model for llm in llms["forecasters"]] == _CONFIGURED


def test_a_fully_listed_roster_runs_the_free_singletons_untouched(free_singletons: dict[str, Any]) -> None:
    llms = _run_main(_ids(*_CONFIGURED, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL))
    assert llms["forecasters"] is free_singletons["FORECASTER_LLMS"]
    assert [llm.model for llm in llms["forecasters"]] == _CONFIGURED
    assert llms["parser"] is free_singletons["PARSER_LLM"]
    assert llms["parser"].model == FREE_TIER_SUPPORT_MODEL


def test_a_swap_with_no_replacement_still_rebuilds_the_run(free_singletons: dict[str, Any]) -> None:
    """Every listed slug but the standby: its record says replacement=none, and the import-time LLMs, built before
    the list was read, must still give way to ones built after it."""
    llms = _run_main(_ids(*_CONFIGURED, FREE_TIER_SUPPORT_MODEL, *llm_configs.FREE_TIER_SUPPORT_MODEL_FALLBACKS))
    assert free_singletons["PARSER_LLM"].alternate_model == _LIGHTNING
    assert llms["parser"] is not free_singletons["PARSER_LLM"]
    assert llms["forecasters"] is not free_singletons["FORECASTER_LLMS"]
    assert [llm.model for llm in llms["forecasters"]] == _CONFIGURED


def test_a_delisted_stand_in_leaves_the_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review's case: lightning is the standby and the parser's stand-in, no slot, and is delisted alone. The
    only record is the standby's replacement=none, and the parser must not keep the dead stand-in."""
    slots = (_CONFIGURED[0], "openrouter/vendor/other-slot:free", _CONFIGURED[2])
    monkeypatch.setattr(llm_configs, "_FREE_TIER_FORECASTER_SLOTS", [(model, {}) for model in slots])
    monkeypatch.setattr(fallback_openrouter, "FREE_TIER_FORECASTER_MODELS", slots)
    monkeypatch.setattr(llm_configs, "FREE_TIER_STANDBY_FORECASTER_MODEL", _LIGHTNING)
    stale = llm_configs._build_parser_llm()
    assert stale.alternate_model == _LIGHTNING  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "PARSER_LLM", stale)
    llms = _run_main(_ids(*slots, FREE_TIER_SUPPORT_MODEL, *llm_configs.FREE_TIER_SUPPORT_MODEL_FALLBACKS[1:]))
    assert llms["parser"].alternate_model == llm_configs.FREE_TIER_SUPPORT_MODEL_FALLBACKS[1]


def test_a_listed_standby_reaches_the_bot() -> None:
    llms = _run_main(_ids(*_CONFIGURED, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL))
    assert llms["standby_forecaster"].model == FREE_TIER_STANDBY_FORECASTER_MODEL


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param((*_CONFIGURED, FREE_TIER_SUPPORT_MODEL), id="delisted"),
        pytest.param((*_CONFIGURED[1:], *_FALLBACKS, FREE_TIER_SUPPORT_MODEL), id="a-slot-healed-onto-it"),
    ],
)
def test_no_standby_reaches_the_bot_when_the_check_rules_it_out(listed: tuple[str, ...]) -> None:
    llms = _run_main(_ids(*listed))
    assert "standby_forecaster" not in llms
