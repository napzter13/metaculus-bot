"""Self-healing free roster: swap a ``:free`` slug OpenRouter no longer lists for the next one it does.

OpenRouter retires free variants without notice. Two of the three free forecaster slots went dark
(``qwen/qwen3.8-27b:free`` answered for five hours on 2026-10-05 and never again, then
``nvidia/nemotron-3-super-120b-a12b:free`` after 2026-10-20), and from 2026-10-20 to 2026-12-14 the bot
published its "median of three" from one model while every health signal stayed green. The model ids live in
``llm_configs`` and ``constants``; this module only checks them against the public model list and
records which configured slug runs as which served one for the rest of the process.

``check_free_roster`` runs once, at run start (``cli.main``), before any LLM is built for the run.
It reads ``OPENROUTER_MODELS_URL`` (public, no key, free). A configured slug missing from the list is
swapped for the first entry of its ordered fallback list that IS listed and is not already in use,
and the swap is logged as an alertable ``FREE_ROSTER_SWAP`` WARNING, which the Kira scheduler turns
into an AMBER status until the roster in code is fixed. When no listed fallback is left the slug
is kept (it fails on its own, as before) and the marker says ``replacement=none``.

A failed list read changes nothing: the configured roster runs exactly as it did before this module
existed, and ``FREE_ROSTER_CHECK: status=unavailable`` says so. A listed slug can still refuse every
call (inkling:free answered 403 while listed, 2026-10-05); the list cannot see that, which is why the
scheduler's survival streak exists beside this check.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

from metaculus_bot.constants import FREE_ROSTER_LIST_TIMEOUT_S, OPENROUTER_MODELS_URL

logger = logging.getLogger(__name__)

_OPENROUTER_PREFIX = "openrouter/"

# configured slug -> the served slug it runs as in this process. Filled only by check_free_roster.
_swaps: dict[str, str] = {}


@dataclass(frozen=True)
class FreeSlugSwap:
    """One configured slug the model list did not carry, and what runs in its place (None: nothing)."""

    role: str
    configured: str
    replacement: str | None


@dataclass(frozen=True)
class FreeRole:
    """A role's configured free slugs (in slot order) and its ordered fallback list."""

    role: str
    configured: Sequence[str]
    fallbacks: Sequence[str]


def _listed_id(slug: str) -> str:
    """The model list's id for a litellm slug: ``openrouter/z-ai/glm-5.3:free`` -> ``z-ai/glm-5.3:free``."""
    return slug.removeprefix(_OPENROUTER_PREFIX)


def fetch_served_model_ids(*, timeout: float = FREE_ROSTER_LIST_TIMEOUT_S) -> frozenset[str]:
    """Every model id on OpenRouter's public list. Raises on any transport, status or shape problem."""
    response = httpx.get(OPENROUTER_MODELS_URL, timeout=timeout)
    response.raise_for_status()
    ids = frozenset(str(entry["id"]) for entry in response.json()["data"])
    if not ids:
        # An empty list would swap every slot for nothing; treat it as an unreadable list instead.
        raise ValueError("OpenRouter model list is empty")
    return ids


def plan_swaps(role: FreeRole, served: frozenset[str]) -> list[FreeSlugSwap]:
    """The swaps one role needs against ``served``: pure, so the choice is testable without a network."""
    in_use = {slug for slug in role.configured if _listed_id(slug) in served}
    swaps: list[FreeSlugSwap] = []
    for slug in role.configured:
        if _listed_id(slug) in served:
            continue
        replacement = next(
            (alt for alt in role.fallbacks if _listed_id(alt) in served and alt not in in_use),
            None,
        )
        if replacement is not None:
            in_use.add(replacement)
        swaps.append(FreeSlugSwap(role=role.role, configured=slug, replacement=replacement))
    return swaps


def resolve_free_slug(slug: str) -> str:
    """The slug that runs for ``slug`` in this process: its swap if the run-start check made one."""
    return _swaps.get(slug, slug)


def reset_free_roster_swaps() -> None:
    """Forget every swap (tests; a process runs the check once)."""
    _swaps.clear()


def check_free_roster(
    roles: Sequence[FreeRole],
    *,
    fetch: Callable[[], frozenset[str]] | None = None,
) -> list[FreeSlugSwap]:
    """Check every role against the live list, record the swaps, log the markers; returns the swaps.

    The configured roster stays in force on ANY failure to read the list, so this check can only
    ever replace a slug the list positively says is gone. No role (a funded run) reads nothing.
    """
    if not roles:
        return []
    try:
        # Late-bound so a test patches the module attribute; the default reads the live list.
        served = (fetch or fetch_served_model_ids)()
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("FREE_ROSTER_CHECK: status=unavailable error=%s", type(exc).__name__)
        return []
    swaps = [swap for role in roles for swap in plan_swaps(role, served)]
    for swap in swaps:
        logger.warning(
            "FREE_ROSTER_SWAP: role=%s configured=%s replacement=%s",
            swap.role,
            swap.configured,
            swap.replacement or "none",
        )
        if swap.replacement is not None:
            _swaps[swap.configured] = swap.replacement
    logger.info(
        "FREE_ROSTER_CHECK: status=ok listed=%d checked=%d swaps=%d",
        len(served),
        sum(len(role.configured) for role in roles),
        len(swaps),
    )
    return swaps
