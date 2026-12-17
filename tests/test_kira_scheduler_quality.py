"""Honest health: a workflow whose runs exit 0 but forecast on too few models, or without research, is AMBER.

2026-10-20 to 2026-12-14 every question published on one free model of three, and AskNews answered
402 on every question from some point on, while status.json said green: each run with a question
exited non-zero (red), and the next empty run 20 minutes later reset it to green. The scheduler now
reads the bot's own markers from the whole log and keeps the verdict across runs, so an empty run
cannot wash it out. Children here print the marker lines a real run prints; no bot code runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_kira_scheduler_runtime import _OK_LINE, _ONLY_TOURNAMENT, _make, _settle, _status, _t

from kira_scheduler import store
from kira_scheduler.scheduler import LOW_SURVIVAL_AMBER_STREAK, Scheduler

# Each slot's child prints whatever the test last wrote to ``lines``.
_CHILD = "import sys\nprint(open(sys.argv[1].replace('flag', 'lines')).read())"
_SLOT_TICKS = [_t(10, 4), _t(10, 24), _t(10, 44), _t(11, 4), _t(11, 24), _t(11, 44)]

_MODELS = "nemotron-3-ultra-550b-a55b:free"


def _survived(qid: int, survived: int, configured: int = 3) -> str:
    return f"FORECASTERS_SURVIVED: question={qid} survived={survived}/{configured} models={_MODELS}"


def _primary(qid: int, status: str, fallback: str | None = None) -> str:
    tail = f" fallback={fallback}" if fallback else ""
    return f"RESEARCH_PRIMARY: question={qid} provider=asknews status={status}{tail}"


def _run(**counts: int) -> list[str]:
    """One run's RESEARCH_PRIMARY lines: ``ok=3, errored=2, gdelt=4`` (a stand-in name means status=fallback)."""
    lines: list[str] = []
    for name, count in counts.items():
        for _ in range(count):
            qid = len(lines) + 1
            if name in {"ok", "errored", "deadline", "empty", "inactive"}:
                lines.append(_primary(qid, name))
            else:
                lines.append(_primary(qid, "fallback", name))
    return lines


_SWAP = (
    "FREE_ROSTER_SWAP: role=forecaster configured=openrouter/qwen/qwen3.8-27b:free "
    "replacement=openrouter/z-ai/glm-5.3:free"
)
_CHECK_OK = "FREE_ROSTER_CHECK: status=ok listed=468 checked=4 swaps=1"
_CHECK_CLEAN = "FREE_ROSTER_CHECK: status=ok listed=468 checked=4 swaps=0"
_CHECK_DOWN = "FREE_ROSTER_CHECK: status=unavailable error=ConnectError"


def _walk(tmp_path: Path, runs: list[list[str]]) -> Scheduler:
    """One tournament run per entry, each printing its lines then the clean summary line (exit 0)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    sched = _make(tmp_path, code=_CHILD, environ=_ONLY_TOURNAMENT)
    sched.startup(_t(10, 3, 30))
    for moment, lines in zip(_SLOT_TICKS, runs, strict=False):
        (tmp_path / "lines").write_text("\n".join([*lines, _OK_LINE]))
        _settle(sched, moment)
    return sched


def _view(sched: Scheduler) -> dict:
    return _status(sched)["workflows"]["tournament"]


class TestLowSurvival:
    def test_the_threshold_is_three_questions(self) -> None:
        assert LOW_SURVIVAL_AMBER_STREAK == 3

    def test_two_questions_on_one_model_are_not_yet_amber(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_survived(1, 1)], [_survived(2, 1)]])
        assert _view(sched)["low_survival_streak"] == 2
        assert _status(sched)["health"] == "green"

    def test_three_in_a_row_across_runs_is_amber_with_the_reason_in_the_summary(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_survived(1, 1)], [_survived(2, 1), _survived(3, 1)]])
        status = _status(sched)
        assert _view(sched)["last_survival"] == "1/3"
        assert _view(sched)["health"] == "amber"
        assert status["health"] == "amber"
        assert status["summary"].startswith("AMBER: tournament forecasters 1/3 on 3 questions in a row. ")
        assert len(status["summary"]) <= 200

    def test_an_empty_run_after_does_not_wash_it_back_to_green(self, tmp_path: Path) -> None:
        """The exact failure: one run with questions, then many empty runs each saying green."""
        sched = _walk(tmp_path, [[_survived(1, 1), _survived(2, 1), _survived(3, 1)], [], [], []])
        assert _status(sched)["health"] == "amber"

    def test_a_question_on_two_of_three_resets_the_streak(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_survived(1, 1), _survived(2, 1), _survived(3, 1)], [_survived(4, 2)]])
        assert _view(sched)["low_survival_streak"] == 0
        assert _status(sched)["health"] == "green"

    def test_a_question_that_fell_below_the_publish_floor_counts_as_low(self, tmp_path: Path) -> None:
        unpublished = "Only 0/3 forecasters succeeded for Q 7 (need >= 1); skipping publication."
        sched = _walk(tmp_path, [[_survived(1, 1), unpublished, _survived(2, 1)]])
        assert _view(sched)["low_survival_streak"] == 3
        assert _view(sched)["last_survival"] == "1/3"

    def test_the_whole_log_is_read_not_just_the_tail(self, tmp_path: Path) -> None:
        """A long run's early questions sit outside the 256 KB tail summarize_log reads."""
        filler = ["x" * 1000] * 400
        sched = _walk(tmp_path, [[_survived(1, 1), _survived(2, 1), _survived(3, 1), *filler]])
        assert _view(sched)["low_survival_streak"] == 3


class TestResearchDown:
    def test_a_run_whose_every_primary_errored_is_amber(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "errored"), _primary(2, "errored")]])
        status = _status(sched)
        assert _view(sched)["research_down"] is True
        assert status["health"] == "amber"
        assert "research down (asknews errored all run)" in status["summary"]

    def test_a_primary_majority_is_up(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [_run(ok=11, errored=9)])
        assert _view(sched)["research_down"] is False
        assert _status(sched)["health"] == "green"

    def test_half_is_not_a_majority(self, tmp_path: Path) -> None:
        """One ok question of two used to clear the verdict; a run is up only on a strict majority."""
        sched = _walk(tmp_path, [_run(ok=1, errored=1)])
        status = _status(sched)
        assert status["health"] == "amber"
        assert "research thin: asknews ok 1/2" in status["summary"]

    def test_it_holds_through_empty_runs_and_clears_when_research_returns(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "errored")], [], [_primary(2, "ok")]])
        assert _status(sched)["health"] == "green"
        held = _walk(tmp_path / "held", [[_primary(1, "errored")], [], []])
        assert _status(held)["health"] == "amber"

    def test_a_deadline_on_every_question_is_down_too(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "deadline"), _primary(2, "errored")]])
        assert _view(sched)["research_down"] is True
        assert "research down (asknews deadline/errored all run)" in _status(sched)["summary"]

    @pytest.mark.parametrize("status", ["empty", "deadline", "errored", "fallback"])
    def test_every_status_but_ok_and_inactive_is_down(self, tmp_path: Path, status: str) -> None:
        assert _view(_walk(tmp_path, [[_primary(1, status)]]))["research_down"] is True

    def test_one_gdelt_answer_in_twenty_is_not_green(self, tmp_path: Path) -> None:
        """Review of 3ed036d: with ``fallback`` counted as up, one GDELT answer cleared a run of twenty."""
        sched = _walk(tmp_path, [_run(errored=19, gdelt=1)])
        status = _status(sched)
        assert status["health"] == "amber"
        assert "research thin: asknews down, gdelt 1/20" in status["summary"]

    def test_gdelt_carrying_every_question_is_still_amber_and_named(self, tmp_path: Path) -> None:
        """2026-12-14: AskNews 402 on every question, GDELT in its place. Better than nothing, never green."""
        sched = _walk(tmp_path, [_run(gdelt=20)])
        assert _view(sched)["research_down"] is True
        assert "research thin: asknews down, gdelt 20/20" in _status(sched)["summary"]

    def test_a_partial_run_names_the_primary_share_and_each_stand_in(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [_run(ok=4, errored=2, gdelt=3, openrouter=1)])
        assert "research thin: asknews ok 4/10, gdelt 3/10, openrouter 1/10" in _status(sched)["summary"]

    def test_a_funded_runs_paid_fallback_is_degraded_too(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [_run(perplexity=3)])
        assert _status(sched)["health"] == "amber"
        assert "research thin: asknews down, perplexity 3/3" in _status(sched)["summary"]

    def test_a_fallback_line_without_a_name_still_counts(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "fallback")]])
        assert "research thin: asknews down, unknown 1/1" in _status(sched)["summary"]

    def test_a_majority_with_a_few_stand_ins_is_up(self, tmp_path: Path) -> None:
        assert _status(_walk(tmp_path, [_run(ok=6, gdelt=5)]))["health"] == "green"

    def test_gdelt_as_the_primary_is_never_up(self, tmp_path: Path) -> None:
        """No AskNews keys on the free tier: the ladder picks GDELT as the primary, and its ok is still headlines."""
        lines = [f"RESEARCH_PRIMARY: question={q} provider=gdelt status=ok" for q in range(1, 11)]
        sched = _walk(tmp_path, [lines])
        status = _status(sched)
        assert status["health"] == "amber"
        assert "research thin: asknews absent, gdelt 10/10" in status["summary"]

    def test_gdelt_as_the_primary_finding_nothing_is_down(self, tmp_path: Path) -> None:
        lines = [f"RESEARCH_PRIMARY: question={q} provider=gdelt status=empty" for q in range(1, 4)]
        assert "research down (gdelt empty all run)" in _status(_walk(tmp_path, [lines]))["summary"]

    def test_gdelt_primary_partly_answering_counts_only_its_answers(self, tmp_path: Path) -> None:
        lines = [f"RESEARCH_PRIMARY: question={q} provider=gdelt status=ok" for q in range(1, 4)]
        lines += [f"RESEARCH_PRIMARY: question={q} provider=gdelt status=empty" for q in range(4, 6)]
        assert "research thin: asknews absent, gdelt 3/5" in _status(_walk(tmp_path, [lines]))["summary"]

    def test_research_returning_clears_a_thin_verdict(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [_run(gdelt=3), _run(ok=3)])
        assert _status(sched)["health"] == "green"

    def test_inactive_is_off_by_design_not_down(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "inactive"), _primary(2, "inactive")]])
        assert _view(sched)["research_down"] is False
        assert _status(sched)["health"] == "green"


class TestANewReasonIsNeverBuriedBehindAStandingOne:
    """research_down stays on for as long as the AskNews wallet is empty, so it must not be the first thing a
    reader sees when a forecaster slot dies or the roster swaps: those go first, the standing outage last."""

    def test_low_survival_after_research_down_leads_the_summary(self, tmp_path: Path) -> None:
        sched = _walk(
            tmp_path,
            [[_primary(1, "errored")], [_survived(1, 1), _survived(2, 1), _survived(3, 1), _primary(2, "errored")]],
        )
        summary = _status(sched)["summary"]
        assert summary.startswith("AMBER: tournament forecasters 1/3 on 3 questions in a row; "), summary
        assert summary.index("forecasters 1/3") < summary.index("research down")

    def test_a_roster_swap_leads_too(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "errored")], [_SWAP, _CHECK_OK]])
        assert _status(sched)["summary"].startswith("AMBER: tournament free roster swapped qwen3.8-27b->glm-5.3; ")

    def test_one_research_outage_across_workflows_takes_one_slot_last(self, tmp_path: Path) -> None:
        sched = _make(tmp_path, environ={"WORKFLOW_MANTIC_ENABLED": "false"})
        sched.startup(_t(10, 3, 30))
        down = {"research_down": True, "research_down_provider": "asknews", "research_down_statuses": "errored"}
        sched._state["workflows"]["tournament"] = {**down, "last_rc": 0}
        sched._state["workflows"]["minibench"] = {
            **down,
            "last_rc": 0,
            "low_survival_streak": 4,
            "last_survival": "1/3",
        }
        summary = sched.status(_t(10, 4))["summary"]
        assert summary.startswith(
            "AMBER: minibench forecasters 1/3 on 4 questions in a row; "
            "tournament+minibench research down (asknews errored all run). "
        ), summary


class TestTheStandbyNeverMasksASlot:
    """Queue 6: a free standby that answered for a dropped slot is reported apart (``standby=1``); the streak
    counts the configured slots, so three questions each carried by one slot and the standby are still amber."""

    def test_slot_survival_counts_without_the_standby(self, tmp_path: Path) -> None:
        line = "FORECASTERS_SURVIVED: question={q} survived=1/3 models=a:free,lightning:free standby=1"
        sched = _walk(tmp_path, [[line.format(q=q) for q in range(LOW_SURVIVAL_AMBER_STREAK)]])
        assert _view(sched)["low_survival_streak"] == LOW_SURVIVAL_AMBER_STREAK
        assert _view(sched)["last_survival"] == "1/3"
        assert _status(sched)["health"] == "amber"

    def test_a_delisted_standby_is_no_roster_problem(self, tmp_path: Path) -> None:
        standby_swap = (
            "FREE_ROSTER_SWAP: role=forecaster_standby configured=openrouter/nvidia/nemotron-3.5-lightning:free "
            "replacement=none"
        )
        sched = _walk(tmp_path, [[standby_swap, _CHECK_OK]])
        assert _view(sched)["roster_swaps"] == []
        assert _status(sched)["health"] == "green"
        both = _walk(tmp_path / "both", [[standby_swap, _SWAP, _CHECK_OK]])
        assert _view(both)["roster_swaps"] == ["qwen3.8-27b->glm-5.3"]
        assert _status(both)["health"] == "amber"


class TestRosterSwap:
    def test_a_swap_is_amber_until_a_clean_check(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_SWAP, _CHECK_OK]])
        status = _status(sched)
        assert _view(sched)["roster_swaps"] == ["qwen3.8-27b->glm-5.3"]
        assert status["health"] == "amber"
        assert "free roster swapped qwen3.8-27b->glm-5.3" in status["summary"]
        cleared = _walk(tmp_path / "cleared", [[_SWAP, _CHECK_OK], [_CHECK_CLEAN]])
        assert _status(cleared)["health"] == "green"

    def test_an_unreadable_list_keeps_the_last_known_swaps(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_SWAP, _CHECK_OK], [_CHECK_DOWN]])
        assert _status(sched)["health"] == "amber"


def test_red_still_wins_over_amber(tmp_path: Path) -> None:
    sched = _make(
        tmp_path,
        code="import sys\nfor q in range(3):\n    print(f'FORECASTERS_SURVIVED: question={q} survived=1/3 models=m')\nsys.exit(1)",
        environ=_ONLY_TOURNAMENT,
    )
    sched.startup(_t(10, 3, 30))
    _settle(sched, _SLOT_TICKS[0])
    assert _status(sched)["health"] == "red"


def test_scan_quality_reads_the_bot_markers_in_order(tmp_path: Path) -> None:
    log = tmp_path / "run.log"
    log.write_text(
        "\n".join(
            [
                f"2026-12-11 18:10:57,638 - metaculus_bot.forecaster - INFO - {_survived(47197, 1)}",
                f"2026-12-11 18:04:02,380 - metaculus_bot.research.orchestrator - INFO - {_primary(47197, 'errored')}",
                f"2026-12-11 18:04:03,000 - metaculus_bot.research.orchestrator - INFO - "
                f"{_primary(47198, 'fallback', 'gdelt')}",
                f"2026-12-11 18:03:10,000 - metaculus_bot.free_roster - WARNING - {_SWAP}",
                f"2026-12-11 18:03:10,001 - metaculus_bot.free_roster - INFO - {_CHECK_OK}",
            ]
        )
    )
    assert store.scan_quality(log) == {
        "survival": [(1, 3)],
        "primary": [("asknews", "errored", None), ("asknews", "fallback", "gdelt")],
        "roster_checked": True,
        "roster_swaps": ["qwen3.8-27b->glm-5.3"],
        "tournament_fallback": None,
    }


_SET_OK = "TOURNAMENT_SET: ids=fall-futureeval-2026,spring-futureeval-2027 source=api reason=ok"
_SET_DOWN = "TOURNAMENT_SET: ids=fall-futureeval-2026 source=configured reason=unavailable"
_SET_ODD = "TOURNAMENT_SET: ids=fall-futureeval-2026 source=configured reason=implausible"
_SET_GAP = "TOURNAMENT_SET: ids=fall-futureeval-2026 source=configured reason=none_open"


class TestTournamentDiscovery:
    """Queue 9: a tournament run that could not read the tournaments list forecasts the configured season alone,
    and a new season would go unforecast, so it is amber until a run reads the list again."""

    @pytest.mark.parametrize("line", [_SET_DOWN, _SET_ODD])
    def test_a_fallback_is_amber_until_the_list_reads_again(self, tmp_path: Path, line: str) -> None:
        sched = _walk(tmp_path, [[line]])
        summary = _status(sched)["summary"]
        assert _status(sched)["health"] == "amber"
        reason = line.split("reason=")[1]
        assert summary.startswith(f"AMBER: tournament season discovery {reason}, forecast fall-futureeval-2026 only"), (
            summary
        )
        cleared = _walk(tmp_path / "cleared", [[line], [_SET_OK]])
        assert _status(cleared)["health"] == "green"

    def test_no_open_season_is_no_failure(self, tmp_path: Path) -> None:
        assert _status(_walk(tmp_path, [[_SET_GAP]]))["health"] == "green"

    def test_a_run_without_the_line_keeps_the_verdict(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_SET_DOWN], [_survived(1, 3)]])
        assert _status(sched)["health"] == "amber"

    def test_it_ranks_after_the_roster_and_before_research(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "errored"), _SET_DOWN, _SWAP, _CHECK_OK]])
        summary = _status(sched)["summary"]
        assert summary.index("free roster swapped") < summary.index("season discovery") < summary.index("research")
