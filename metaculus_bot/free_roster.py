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
existed, and ``FREE_ROSTER_CHECK: status=unavailable`` says so. Nor does an implausible one (no more
than ``FREE_ROSTER_MIN_LISTED_IDS`` ids, or neither a configured slug nor ``FREE_ROSTER_MIN_FREE_IDS``
``:free`` ids on it): ``status=implausible``, because a partial list would swap working slots for
fallbacks known to be worse, while a long list full of free ids still heals when every configured slug
went at once. Swaps are kept per role (one slug can serve two roles), and the ids the check read are kept
for ``next_listed_free``, the stand-in a 429 retries on (``fallback_openrouter.FreeSupportLlm``). A listed slug can still refuse every
call (inkling:free answered 403 while listed, 2026-10-05); the list cannot see that, which is why the
scheduler's survival streak exists beside this check.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass

import httpx

from metaculus_bot.constants import (
    FREE_ROSTER_LIST_TIMEOUT_S,
    FREE_ROSTER_LIST_WALL_S,
    FREE_ROSTER_MIN_FREE_IDS,
    FREE_ROSTER_MIN_LISTED_IDS,
    OPENROUTER_MODELS_URL,
)

logger = logging.getLogger(__name__)

_OPENROUTER_PREFIX = "openrouter/"

# configured slug -> the served slug it runs as in this process. Filled only by check_free_roster.
# (role, configured slug) -> the served slug it runs as in this process. Keyed by role too, because one slug
# can serve two roles (glm-5.3 is a forecaster fallback and the structured support model) and each role heals
# from its own fallback list.
_swaps: dict[tuple[str, str], str] = {}
# The ids the last successful check read; None when no check read the list in this process.
_served: frozenset[str] | None = None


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


def _within_wall_clock[T](fn: Callable[[], T], wall_s: float) -> T:
    """``fn()``, or ``TimeoutError`` once ``wall_s`` has passed, whatever ``fn`` is stuck in.

    httpx's timeout bounds each operation, not the read: a body trickling in one byte per read, or a
    blocking DNS lookup (which no httpx timeout covers), can hold a run far longer. The call runs in a
    daemon thread that is abandoned on timeout; it holds no lock and writes nothing, so leaving it costs
    one idle socket until the process exits.
    """
    outcome: dict[str, T] = {}
    failure: list[BaseException] = []

    def _run() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001  # HARNESS-SCAN-EXEMPT-broad-except  # handed to the caller's thread, re-raised there
            failure.append(exc)

    worker = threading.Thread(target=_run, name="free-roster-list", daemon=True)
    worker.start()
    worker.join(wall_s)
    if worker.is_alive():
        raise TimeoutError(f"model list read exceeded {wall_s:.0f}s")
    if failure:
        raise failure[0]
    return outcome["value"]


def _implausible(roles: Sequence[FreeRole], served: frozenset[str]) -> bool:
    """A list too short to be OpenRouter's, or one carrying neither a configured slug nor a handful of free ids.

    The second test alone would freeze the roster exactly when it most needs healing (every configured
    slug delisted at once), so a long list with at least ``FREE_ROSTER_MIN_FREE_IDS`` ``:free`` ids is
    trusted even when none of ours is on it.
    """
    if len(served) <= FREE_ROSTER_MIN_LISTED_IDS:
        return True
    configured = [slug for role in roles for slug in role.configured]
    if any(_listed_id(slug) in served for slug in configured):
        return False
    return sum(1 for model_id in served if model_id.endswith(":free")) < FREE_ROSTER_MIN_FREE_IDS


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


def resolve_free_slug(slug: str, *, role: str) -> str:
    """The slug that runs for ``slug`` in ``role`` in this process: its swap if the run-start check made one."""
    return _swaps.get((role, slug), slug)


def next_listed_free(current: str, fallbacks: Sequence[str], *, avoid: Collection[str] = ()) -> str | None:
    """The first of ``fallbacks`` other than ``current`` and outside ``avoid`` that the last read list carries.

    Any listed one when no check read the list. The stand-in a 429 retries on, and the replacement for a
    support slug a live forecaster holds (fallback_openrouter.build_free_support_llm): a model OpenRouter
    delisted would only turn one failure into another, so when the run-start check read the list it is
    consulted.
    """
    return first_listed_free(fallbacks, avoid={*avoid, current})


def first_listed_free(candidates: Sequence[str], *, avoid: Collection[str] = ()) -> str | None:
    """The first of ``candidates`` outside ``avoid`` that the last read list carries; any, when none was read."""
    for slug in candidates:
        if slug not in avoid and (_served is None or _listed_id(slug) in _served):
            return slug
    return None


def reset_free_roster_swaps() -> None:
    """Forget every swap and the list read (tests; a process runs the check once)."""
    global _served  # noqa: PLW0603  # module state the run-start check owns; reset for tests
    _swaps.clear()
    _served = None


def check_free_roster(
    roles: Sequence[FreeRole],
    *,
    fetch: Callable[[], frozenset[str]] | None = None,
) -> list[FreeSlugSwap]:
    """Check every role against the live list, record the swaps, log the markers; returns the swaps.

    The configured roster stays in force on ANY failure to read the list, so this check can only
    ever replace a slug the list positively says is gone. No role (a funded run) reads nothing.
    """
    global _served  # noqa: PLW0603  # module state this check owns: the list read, for next_listed_free
    if not roles:
        return []
    try:
        # Late-bound so a test patches the module attribute; the default reads the live list.
        served = _within_wall_clock(fetch or fetch_served_model_ids, FREE_ROSTER_LIST_WALL_S)
    except Exception as exc:  # noqa: BLE001  # HARNESS-SCAN-EXEMPT-broad-except  # any failure to read the list keeps the configured roster, never ends the run
        logger.warning("FREE_ROSTER_CHECK: status=unavailable error=%s", type(exc).__name__)
        return []
    if _implausible(roles, served):
        logger.warning(
            "FREE_ROSTER_CHECK: status=implausible listed=%d checked=%d swaps=0",
            len(served),
            sum(len(role.configured) for role in roles),
        )
        return []
    _served = served
    swaps = [swap for role in roles for swap in plan_swaps(role, served)]
    for swap in swaps:
        logger.warning(
            "FREE_ROSTER_SWAP: role=%s configured=%s replacement=%s",
            swap.role,
            swap.configured,
            swap.replacement or "none",
        )
        if swap.replacement is not None:
            _swaps[(swap.role, swap.configured)] = swap.replacement
    logger.info(
        "FREE_ROSTER_CHECK: status=ok listed=%d checked=%d swaps=%d",
        len(served),
        sum(len(role.configured) for role in roles),
        len(swaps),
    )
    return swaps
