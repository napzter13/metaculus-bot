"""Honest health: a workflow whose runs exit 0 but forecast on too few models, or without research, is AMBER.

2026-10-20 to 2026-12-14 every question published on one free model of three, and AskNews answered
402 on every question from some point on, while status.json said green: each run with a question
exited non-zero (red), and the next empty run 20 minutes later reset it to green. The scheduler now
reads the bot's own markers from the whole log and keeps the verdict across runs, so an empty run
cannot wash it out. Children here print the marker lines a real run prints; no bot code runs.
"""

from __future__ import annotations

from pathlib import Path

from test_kira_scheduler_runtime import _OK_LINE, _ONLY_TOURNAMENT, _make, _settle, _status, _t

from kira_scheduler import store
from kira_scheduler.scheduler import LOW_SURVIVAL_AMBER_STREAK, Scheduler

# Each slot's child prints whatever the test last wrote to ``lines``.
_CHILD = "import sys\nprint(open(sys.argv[1].replace('flag', 'lines')).read())"
_SLOT_TICKS = [_t(10, 4), _t(10, 24), _t(10, 44), _t(11, 4), _t(11, 24), _t(11, 44)]

_MODELS = "nemotron-3-ultra-550b-a55b:free"


def _survived(qid: int, survived: int, configured: int = 3) -> str:
    return f"FORECASTERS_SURVIVED: question={qid} survived={survived}/{configured} models={_MODELS}"


def _primary(qid: int, status: str) -> str:
    return f"RESEARCH_PRIMARY: question={qid} provider=asknews status={status}"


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

    def test_one_question_with_research_is_not_down(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "errored"), _primary(2, "ok")]])
        assert _view(sched)["research_down"] is False
        assert _status(sched)["health"] == "green"

    def test_it_holds_through_empty_runs_and_clears_when_research_returns(self, tmp_path: Path) -> None:
        sched = _walk(tmp_path, [[_primary(1, "errored")], [], [_primary(2, "ok")]])
        assert _status(sched)["health"] == "green"
        held = _walk(tmp_path / "held", [[_primary(1, "errored")], [], []])
        assert _status(held)["health"] == "amber"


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
                f"2026-12-11 18:03:10,000 - metaculus_bot.free_roster - WARNING - {_SWAP}",
                f"2026-12-11 18:03:10,001 - metaculus_bot.free_roster - INFO - {_CHECK_OK}",
            ]
        )
    )
    assert store.scan_quality(log) == {
        "survival": [(1, 3)],
        "primary": [("asknews", "errored")],
        "roster_checked": True,
        "roster_swaps": ["qwen3.8-27b->glm-5.3"],
    }
