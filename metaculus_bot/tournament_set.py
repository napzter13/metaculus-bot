"""Which Metaculus bot tournaments a tournament run forecasts: every open FutureEval season, found at run start.

Bot seasons overlap (Spring 2026 opened on 2026-01-05 while Fall 2025 still ran), and the next one is published
under a slug nobody knows in advance, so a hard-coded ``TOURNAMENT_ID`` alone misses the first days of every
season. The run reads Metaculus's public tournaments list once and keeps the projects that look like a bot
season and are open now; ``TOURNAMENT_ID`` stays in the set while it is open, and is the whole set whenever the
list cannot be read or looks wrong. Receipt: docs/constants.md "Tournament set discovery".
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from forecasting_tools import MetaculusApi
from forecasting_tools.helpers.metaculus_client import MetaculusClient

from metaculus_bot.constants import (
    BOT_TOURNAMENT_NAME_PATTERN,
    BOT_TOURNAMENT_SLUG_PATTERN,
    FORECASTING_PERMISSIONS,
    METACULUS_TOURNAMENTS_PATH,
    TOURNAMENT_END_DATE,
    TOURNAMENT_ID,
    TOURNAMENT_LIST_TIMEOUT_S,
    TOURNAMENT_LIST_WALL_S,
    TOURNAMENT_SET_MAX,
)
from metaculus_bot.free_roster import within_wall_clock

logger = logging.getLogger(__name__)

SOURCE_API = "api"
SOURCE_CONFIGURED = "configured"
# Why the set is the configured id alone. The first two are failures and turn the Kira status AMBER.
REASON_OK = "ok"
REASON_UNAVAILABLE = "unavailable"
REASON_IMPLAUSIBLE = "implausible"
REASON_NONE_OPEN = "none_open"
FAILURE_REASONS = frozenset({REASON_UNAVAILABLE, REASON_IMPLAUSIBLE})

_NAME_RE = re.compile(BOT_TOURNAMENT_NAME_PATTERN, re.IGNORECASE)
_SLUG_RE = re.compile(BOT_TOURNAMENT_SLUG_PATTERN, re.IGNORECASE)


@dataclass(frozen=True)
class TournamentSet:
    """The tournaments this run forecasts, configured floor first, and where the list came from."""

    ids: tuple[str, ...]
    source: str
    reason: str


def fetch_tournament_rows(*, timeout: float = TOURNAMENT_LIST_TIMEOUT_S) -> list[Any]:
    """Every project on Metaculus's tournaments list, as the API returns it. Raises on transport or status.

    The base URL and token are the ones the bot's own question fetches use (``MetaculusClient``), so the host the
    identity preflight vetted is the one asked; the token only spares the request the anonymous rate limit.
    """
    client = MetaculusClient()
    headers = {"Authorization": f"Token {client.token}"} if client.token else {}
    response = httpx.get(f"{client.base_url}{METACULUS_TOURNAMENTS_PATH}", headers=headers, timeout=timeout)
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise TypeError(f"tournaments list is a {type(rows).__name__}, not a list")
    return rows


def _when(text: object) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _has_prize(value: object) -> bool:
    try:
        return Decimal(str(value)) > 0
    except (InvalidOperation, ValueError):
        return False


def is_open_bot_season(row: dict[str, Any], now: datetime) -> bool:
    """A Metaculus bot season open for forecasting at ``now``.

    The list carries no owner, so "run by Metaculus" rests on what only Metaculus publishes: a ``tournament``
    with a prize pool. Of those, a bot season is named FutureEval or has a slug in the aib / futureeval family,
    and does not exclude bots from its leaderboard. MiniBench has its own workflow and is never in the set.
    """
    name = str(row.get("name") or "")
    slug = str(row.get("slug") or "")
    if row.get("type") != "tournament" or not slug or not _has_prize(row.get("prize_pool")):
        return False
    if "minibench" in f"{name} {slug}".lower() or slug == MetaculusApi.CURRENT_MINIBENCH_ID:
        return False
    if str(row.get("bot_leaderboard_status") or "").startswith("exclude"):
        return False
    if not (_NAME_RE.search(name) or _SLUG_RE.search(slug)):
        return False
    start, end = _when(row.get("start_date")), _when(row.get("forecasting_end_date"))
    return start is not None and end is not None and start <= now < end


def _may_forecast(row: dict[str, Any]) -> bool:
    """The bot's token may forecast on an open season's row (``user_permission``, the caller's own role there).

    A season where it is only a viewer would be researched and forecast at full cost, then refused at every
    publish POST, so it is left out, and said so. The configured season is the floor and is never asked.
    """
    permission = row.get("user_permission")
    if permission in FORECASTING_PERMISSIONS:
        return True
    logger.warning(
        "Tournament set skips open bot season %s: user_permission=%s does not allow forecasting",
        row.get("slug"),
        permission,
    )
    return False


def configured_is_open(now: datetime) -> bool:
    """``TOURNAMENT_ID`` is open through the whole UTC day ``TOURNAMENT_END_DATE`` (check_tournament_dates)."""
    last_day = datetime.strptime(TOURNAMENT_END_DATE, "%Y-%m-%d").replace(tzinfo=UTC)  # stamped UTC by replace()
    return now < last_day + timedelta(days=1)


def _plan(rows: list[Any], now: datetime) -> TournamentSet:
    if not all(isinstance(row, dict) for row in rows):
        return _configured_only(REASON_IMPLAUSIBLE)
    # Every season stays on the list after it ends, so a list without the configured one (an empty one too) is
    # not the real list.
    if not any(row.get("slug") == TOURNAMENT_ID for row in rows):
        return _configured_only(REASON_IMPLAUSIBLE)
    floor = [TOURNAMENT_ID] if configured_is_open(now) else []
    found = sorted(
        (
            row
            for row in rows
            if is_open_bot_season(row, now) and row.get("slug") != TOURNAMENT_ID and _may_forecast(row)
        ),
        key=lambda row: _when(row.get("start_date")) or now,
        reverse=True,  # past the cap, the newest season wins
    )
    ids = [*floor, *(str(row["slug"]) for row in found)]
    if not ids:
        return _configured_only(REASON_NONE_OPEN)
    if len(ids) > TOURNAMENT_SET_MAX:
        logger.warning("Tournament set capped at %d of %d open: %s", TOURNAMENT_SET_MAX, len(ids), ",".join(ids))
    return TournamentSet(ids=tuple(ids[:TOURNAMENT_SET_MAX]), source=SOURCE_API, reason=REASON_OK)


def _configured_only(reason: str) -> TournamentSet:
    return TournamentSet(ids=(TOURNAMENT_ID,), source=SOURCE_CONFIGURED, reason=reason)


def resolve_tournament_set(
    *, now: datetime | None = None, fetch: Callable[[], list[Any]] | None = None
) -> TournamentSet:
    """The run's tournament set, logged as one ``TOURNAMENT_SET`` line; never empty.

    Any failure to read the list (network, 429, a body that is not a list, a wall-clock overrun) or a list that
    does not look like Metaculus's falls back to ``TOURNAMENT_ID``, the bot's behaviour before discovery.
    """
    moment = now or datetime.now(UTC)
    try:
        # Late-bound so a test patches the module attribute; the default reads the live list.
        rows = within_wall_clock(fetch or fetch_tournament_rows, TOURNAMENT_LIST_WALL_S)
    except Exception as exc:  # noqa: BLE001  # HARNESS-SCAN-EXEMPT-broad-except  # any failure keeps the configured tournament, never ends the run
        chosen = _configured_only(REASON_UNAVAILABLE)
        logger.warning(
            "Tournament discovery failed (%s: %s); forecasting %s only", type(exc).__name__, exc, TOURNAMENT_ID
        )
    else:
        chosen = _plan(rows, moment)
    log = logger.warning if chosen.reason in FAILURE_REASONS else logger.info
    log("TOURNAMENT_SET: ids=%s source=%s reason=%s", ",".join(chosen.ids), chosen.source, chosen.reason)
    return chosen


def others_than_configured(ids: Sequence[str]) -> list[str]:
    return [tournament for tournament in ids if tournament != TOURNAMENT_ID]
