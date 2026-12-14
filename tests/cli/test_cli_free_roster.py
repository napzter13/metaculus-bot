"""``cli.main`` runs the free-roster list check before it builds the bot, and hands the bot the healed roster.

The unit tests in ``tests/test_free_roster.py`` prove the swap; only this one proves a real run gets it,
so it fails if the call in ``cli.main`` is removed or moved after the bot is built.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from metaculus_bot import free_roster, llm_configs
from metaculus_bot.cli import main as cli_main
from metaculus_bot.constants import FORECASTER_FREE_TIER_ENABLED_ENV, FREE_TIER_SUPPORT_MODEL, SUPPORT_MODEL_ROUTE_ENV
from tests.cli_test_helpers import _cli_main_test_mode, _forecaster_class

_CONFIGURED = [model for model, _ in llm_configs._FREE_TIER_FORECASTER_SLOTS]
_FALLBACKS = list(llm_configs._FREE_TIER_FORECASTER_FALLBACKS)


@pytest.fixture(autouse=True)
def _free_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(FORECASTER_FREE_TIER_ENABLED_ENV, "true")
    monkeypatch.setenv(SUPPORT_MODEL_ROUTE_ENV, "free")
    free_roster.reset_free_roster_swaps()
    yield
    free_roster.reset_free_roster_swaps()


def _run_main(listed: frozenset[str]) -> dict:
    forecaster_class = _forecaster_class()
    with (
        _cli_main_test_mode(0, forecaster_class=forecaster_class),
        patch.object(free_roster, "fetch_served_model_ids", return_value=listed),
    ):
        cli_main()
    return forecaster_class.call_args.kwargs["llms"]


def _ids(*slugs: str) -> frozenset[str]:
    return frozenset(slug.removeprefix("openrouter/") for slug in slugs)


def test_a_delisted_slot_reaches_the_bot_as_its_stand_in() -> None:
    dead = _CONFIGURED[0]
    llms = _run_main(_ids(*_CONFIGURED[1:], *_FALLBACKS, FREE_TIER_SUPPORT_MODEL))
    models = [llm.model for llm in llms["forecasters"]]
    assert dead not in models
    assert models == [_FALLBACKS[0], *_CONFIGURED[1:]]


def test_a_fully_listed_roster_runs_the_import_time_singletons_untouched() -> None:
    llms = _run_main(_ids(*_CONFIGURED, *_FALLBACKS, FREE_TIER_SUPPORT_MODEL))
    assert llms["forecasters"] is llm_configs.FORECASTER_LLMS
    assert llms["parser"] is llm_configs.PARSER_LLM
