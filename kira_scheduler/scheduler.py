"""The scheduler: fires the three bot workflows on their UTC slots and reports through status.json.

One foreground process, single-threaded. Each tick reaps finished children, enforces the 70 minute
run timeout, fires due slots and refreshes the heartbeat and status files. Behaviour it owns:

- Never two runs of one workflow at once. A slot that arrives mid-run is queued once and starts the
  moment the run ends, which is what the workflows' ``cancel-in-progress: false`` group did.
- Catch-up: at start (and whenever keys appear) a workflow whose latest slot was never handled runs
  at once. A run cut short by SIGTERM leaves its slot unhandled, so the next start repeats it.
- Gate: a workflow without its gate keys logs "not configured" once per slot and does nothing.
- SIGTERM: the children get SIGTERM as a group, then SIGKILL after ``STOP_GRACE_S``; the outcome is
  recorded and the process exits 0 inside kira-earn's ``stop_wait_s`` (90 s).
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from kira_scheduler import env as envmod
from kira_scheduler import store
from kira_scheduler.slots import latest_slot, next_slot
from kira_scheduler.spec import PROGRAM_NAME, WORKFLOWS, Workflow

logger = logging.getLogger("kira_scheduler")

HEARTBEAT_INTERVAL_S = 30
STATUS_INTERVAL_S = 60
TICK_S = 1.0
KILL_GRACE_S = 30
STOP_GRACE_S = 60
SUMMARY_MAX_CHARS = 200
# Consecutive network-blip skips (one per slot of one workflow) before the program reports itself
# unwell. One blip is ordinary (a WAN reconnect), two in a row is worth a look, four is an outage.
TRANSIENT_AMBER_STREAK = 2
TRANSIENT_RED_STREAK = 4
# What a repeated blip most likely is. A flat outage and a wrong host look the same from here, and the
# host is configurable (the bot reads METACULUS_API_BASE_URL), so the red message names both.
BLIP_HOST_HINT = "check the connection, or check the configured host (METACULUS_API_BASE_URL)"
# Run quality, judged from the bot's own markers (store.scan_quality) and kept across runs, so an empty
# run after a bad one cannot turn the status green again. A question is under-forecast when fewer than
# two thirds of its configured forecasters survived (1 of 3: a "median" of one model). Three such
# questions in a row is a roster problem, not bad luck: 2026-10-20 to 12-14 ran on one model of three
# while every run said green.
LOW_SURVIVAL_AMBER_STREAK = 3
# The bot's metaculus_bot.constants.GDELT_GATE_DIR_ENV (the scheduler imports nothing from the bot; a test pins
# the two spellings together).
GDELT_GATE_DIR_ENV = "GDELT_GATE_DIR"
HEALTHY_SURVIVAL = (2, 3)  # survived/configured at or above this fraction is a healthy question
# The primary research provider answered (``ok``) or is off by design (``inactive``, AskNews off-season). A
# run's research is up only when such questions are the strict majority. A fallback answering in its place
# (``fallback``: GDELT headlines on the free tier, a paid search rung on a funded run) is degraded, never up:
# one GDELT answer in twenty must not turn the status green while AskNews is down (review of 3ed036d).
RESEARCH_UP_STATUSES = frozenset({"ok", "inactive"})
# Providers that are a stand-in even when the ladder picks them as the primary: the free tier without AskNews
# keys runs GDELT headlines as its primary, and headlines alone are not research up.
STAND_IN_PROVIDERS = frozenset({"gdelt"})
# Summary order: what can newly go wrong first, so a fresh reason is never hidden behind a standing one
# (research_down stays on for as long as the AskNews wallet is empty).
_REASON_ORDER = ("survival", "roster", "tournament", "research")

CommandFor = Callable[[Workflow], list[str]]


def research_note(primary: Sequence[tuple[str, str, str | None]]) -> str | None:
    """The amber reason one run's ``RESEARCH_PRIMARY`` lines earn, or None when its research is up.

    Up: a real primary answered (or is off by design) on a strict majority of the run's questions. Otherwise
    ``research down (asknews errored all run)`` when nothing stood in, or ``research thin: asknews down,
    gdelt 3/20`` naming every stand-in and, when the primary answered some, its own share. A stand-in chosen
    as the primary (GDELT on the free tier without AskNews keys) is a stand-in still: its ``ok`` is counted as
    its share and never as up (review of 5438c41), and the reason says the primary is absent.
    """
    total = len(primary)
    up = 0
    stand_ins: Counter[str] = Counter()
    for provider, status, fallback in primary:
        if provider in STAND_IN_PROVIDERS:
            stand_ins[provider] += status == "ok"
        elif status in RESEARCH_UP_STATUSES:
            up += 1
        elif status == "fallback":
            stand_ins[fallback or "unknown"] += 1
    if 2 * up > total:
        return None
    stand_ins = +stand_ins  # drop the zero counts
    provider = primary[-1][0]
    if not up and not stand_ins:
        statuses = "/".join(sorted({status for _, status, _ in primary}))
        return f"research down ({provider} {statuses} all run)"
    real = [name for name, _, _ in primary if name not in STAND_IN_PROVIDERS]
    if not real:
        own = "asknews absent"
    elif up:
        own = f"{real[-1]} ok {up}/{total}"
    else:
        own = f"{real[-1]} down"
    shares = ", ".join(f"{name} {count}/{total}" for name, count in sorted(stand_ins.items()))
    return f"research thin: {own}" + (f", {shares}" if shares else "")


@dataclass
class _Run:
    proc: subprocess.Popen[bytes]
    log_path: Path
    log_handle: IO[bytes]
    started: datetime
    slot: datetime
    prev_handled: datetime | None
    term_sent: datetime | None = None
    killed: bool = False
    reason: str | None = None  # "timeout" | "shutdown"


@dataclass(frozen=True)
class _Finished:
    """What is known about a run that has just ended."""

    run: _Run
    rc: int
    error: str | None
    summary: dict[str, Any]
    at: datetime


@dataclass
class _Runtime:
    run: _Run | None = None
    pending: bool = False
    queued_slot: datetime | None = None  # the slot waiting behind a run; NOT yet handled
    notified: datetime | None = None


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%SZ")


def _epoch(moment: datetime | None) -> int | None:
    return int(moment.timestamp()) if moment else None


class Scheduler:
    def __init__(
        self,
        *,
        environ: Mapping[str, str],
        data_dir: Path,
        app_dir: Path,
        workflows: tuple[Workflow, ...] = WORKFLOWS,
        command_for: CommandFor | None = None,
        stop_grace_s: float = STOP_GRACE_S,
        kill_grace_s: float = KILL_GRACE_S,
        started_at: datetime | None = None,
    ) -> None:
        self.environ = dict(environ)
        self.data_dir = data_dir
        self.app_dir = app_dir
        self.workflows = workflows
        self.command_for: CommandFor = command_for or self._default_command
        self.stop_grace_s = stop_grace_s
        self.kill_grace_s = kill_grace_s
        self.started_at = started_at or datetime.now(UTC)
        self._rt = {wf.name: _Runtime() for wf in workflows}
        self._state: dict[str, Any] = {"schema": 1, "workflows": {}}
        self._stop = threading.Event()
        self._stopping = False
        self._last_beat: datetime | None = None
        self._last_status: datetime | None = None
        self._dirty = True

    # ---- paths -------------------------------------------------------------------------------
    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def status_path(self) -> Path:
        return self.data_dir / "status.json"

    @property
    def heartbeat_path(self) -> Path:
        return self.data_dir / "heartbeat"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    def run_dir(self, wf: Workflow) -> Path:
        return self.data_dir / "runs" / wf.name

    def _default_command(self, wf: Workflow) -> list[str]:
        # The workflow's own line, `uv run --frozen --no-dev python main.py [--mode X]`, with the code
        # addressed by path because the working directory is the data dir (the app dir is read-only).
        return [
            "uv",
            "run",
            "--frozen",
            "--no-dev",
            "--project",
            str(self.app_dir),
            "python",
            str(self.app_dir / "main.py"),
            *wf.args,
        ]

    # ---- persisted per-workflow state ---------------------------------------------------------
    def _wstate(self, wf: Workflow) -> dict[str, Any]:
        return self._state["workflows"].setdefault(wf.name, {})

    def _handled(self, wf: Workflow) -> datetime | None:
        return store.parse_iso(self._wstate(wf).get("handled_slot"))

    def _save_state(self) -> None:
        store.write_json_atomic(self.state_path, self._state)
        self._dirty = True

    # ---- lifecycle ----------------------------------------------------------------------------
    def startup(self, now: datetime) -> None:
        for sub in ("runs", "work"):
            store.ensure_dir(self.data_dir / sub)
        loaded = store.read_json(self.state_path)
        if isinstance(loaded.get("workflows"), dict):
            self._state = {"schema": 1, "workflows": loaded["workflows"]}
        self._kill_orphans()
        self._prune()
        self._beat(now)
        missing = envmod.program_missing(self.environ)
        logger.info(
            "started (%s); program %s",
            PROGRAM_NAME,
            "configured" if not missing else f"NOT configured, missing {', '.join(missing)}",
        )
        self._write_status(now)

    def request_stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        self.startup(datetime.now(UTC))
        while not self._stop.is_set():
            self.tick(datetime.now(UTC))
            self._stop.wait(TICK_S)
        self.shutdown(datetime.now(UTC))

    def tick(self, now: datetime) -> None:
        self._reap(now)
        for wf in self.workflows:
            self._consider(wf, now)
        if self._last_beat is None or (now - self._last_beat).total_seconds() >= HEARTBEAT_INTERVAL_S:
            self._beat(now)
        if self._dirty or self._last_status is None or (now - self._last_status).total_seconds() >= STATUS_INTERVAL_S:
            self._write_status(now)

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        """Whether any process is left in the group. ``killpg(pgid, 0)`` sees zombies, so the leader
        must be reaped (``poll``) first or it would hold the group open."""
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def shutdown(self, now: datetime) -> None:
        """SIGTERM every child group, wait ``stop_grace_s`` for the WHOLE group, SIGKILL what is left.

        Waiting on the group and not just the leader is what catches a grandchild that ignores
        SIGTERM: the leader (``uv``) exits, but the group is not empty until its members are gone.
        """
        self._stopping = True
        live = [run for wf in self.workflows if (run := self._rt[wf.name].run) is not None]
        for run in live:
            run.reason = "shutdown"
            self._signal_group(run.proc, signal.SIGTERM)
        deadline = time.monotonic() + self.stop_grace_s
        while time.monotonic() < deadline and self._any_group_alive(live):
            time.sleep(0.05)
        for run in live:
            run.proc.poll()
            if self._group_alive(run.proc.pid):
                self._signal_group(run.proc, signal.SIGKILL)
        settle = time.monotonic() + 5
        while time.monotonic() < settle and self._any_group_alive(live):
            time.sleep(0.02)
        for wf in self.workflows:
            run = self._rt[wf.name].run
            if run is not None:
                self._finish(wf, run, self._final_returncode(run), now)
        self._beat(now)
        self._write_status(now, stopped=True)
        logger.info("stopped")

    @staticmethod
    def _final_returncode(run: _Run) -> int | None:
        """The leader's exit code, or None if it will not die (a child stuck in uninterruptible IO
        survives SIGKILL). Shutdown must still record the run and write the final status, so that case
        is logged and reported as an unknown code rather than raised."""
        try:
            return run.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.error("pid %d did not exit after SIGKILL; recording the stop anyway", run.proc.pid)
            return None

    def _any_group_alive(self, runs: list[_Run]) -> bool:
        alive = False
        for run in runs:
            run.proc.poll()  # reap the leader; a zombie leader would keep its group "alive"
            alive = self._group_alive(run.proc.pid) or alive
        return alive

    # ---- firing -------------------------------------------------------------------------------
    def _consider(self, wf: Workflow, now: datetime) -> None:
        if self._stopping or not envmod.workflow_enabled(wf, self.environ):
            return
        slot = latest_slot(wf.slots, now)
        rt = self._rt[wf.name]
        missing = envmod.workflow_missing(wf, self.environ)
        if missing:
            if rt.notified != slot:
                rt.notified = slot
                logger.info(
                    "%s: not configured (missing %s); nothing to do for slot %s",
                    wf.name,
                    ", ".join(missing),
                    store.iso(slot),
                )
                self._dirty = True
            return
        handled = self._handled(wf)
        if handled is not None and handled >= slot:
            return
        if rt.run is not None:
            # Queued in memory only. Marking the slot handled here would let an interrupted queued run
            # count as done; left unhandled, the run that starts for it records the slot itself.
            if rt.queued_slot != slot:
                rt.queued_slot = slot
                rt.pending = True
                logger.info(
                    "%s: slot %s arrived while a run is in progress; queued behind it", wf.name, store.iso(slot)
                )
            return
        self._start(wf, now, slot)

    def _start(self, wf: Workflow, now: datetime, slot: datetime) -> None:
        stamp = _stamp(now)
        log_dir = self.run_dir(wf)
        store.ensure_dir(log_dir)
        store.ensure_dir(self.work_dir)
        log_path = log_dir / f"{stamp}.log"
        suffix = 1
        while log_path.exists():
            log_path = log_dir / f"{stamp}-{suffix}.log"
            suffix += 1
        run_id = f"kira-{wf.name}-{stamp}"
        child_env = envmod.build_child_env(wf, self.environ, run_id)
        # One GDELT gate for every workflow: tournament and MiniBench can overlap, and GDELT's limit is per client.
        child_env[GDELT_GATE_DIR_ENV] = str(self.work_dir)
        state = self._wstate(wf)
        prev_handled = self._handled(wf)
        handle = log_path.open("ab")
        store.set_file_mode(log_path)
        handle.write(f"# kira-earn {PROGRAM_NAME} {wf.name} slot={store.iso(slot)} started={store.iso(now)}\n".encode())
        handle.flush()
        state["handled_slot"] = store.iso(slot)
        state["last_started"] = store.iso(now)
        try:
            proc = subprocess.Popen(  # noqa: S603  # argv list built here, no shell; env is the allowlisted child env
                self.command_for(wf),
                cwd=self.work_dir,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            handle.write(f"# failed to start: {exc}\n".encode())
            handle.close()
            state.update(
                last_finished=store.iso(now),
                last_rc=127,
                last_error=f"failed to start: {exc}"[:SUMMARY_MAX_CHARS],
                last_interrupted=False,
                pid=None,
            )
            self._save_state()
            logger.error("%s: failed to start: %s", wf.name, exc)
            return
        state["pid"] = proc.pid
        state["last_interrupted"] = False
        self._rt[wf.name].queued_slot = None
        self._save_state()
        self._rt[wf.name].run = _Run(proc, log_path, handle, now, slot, prev_handled)
        logger.info("%s: run started for slot %s (pid %d, log %s)", wf.name, store.iso(slot), proc.pid, log_path.name)

    # ---- children -----------------------------------------------------------------------------
    @staticmethod
    def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)

    def _reap(self, now: datetime) -> None:
        for wf in self.workflows:
            run = self._rt[wf.name].run
            if run is None:
                continue
            rc = run.proc.poll()
            if rc is not None:
                self._finish(wf, run, rc, now)
                continue
            if run.term_sent is None and (now - run.started).total_seconds() >= wf.run_timeout_s:
                run.reason = "timeout"
                run.term_sent = now
                self._signal_group(run.proc, signal.SIGTERM)
                logger.warning("%s: run exceeded %d min; sent SIGTERM", wf.name, wf.run_timeout_s // 60)
            elif (
                run.term_sent is not None
                and not run.killed
                and (now - run.term_sent).total_seconds() >= self.kill_grace_s
            ):
                run.killed = True
                self._signal_group(run.proc, signal.SIGKILL)

    def _record_real_run(self, wf: Workflow, done: _Finished) -> None:
        state = self._wstate(wf)
        interrupted = done.run.reason == "shutdown"
        state.update(
            last_finished=store.iso(done.at),
            last_rc=done.rc,
            last_error=done.error,
            last_interrupted=interrupted,
            last_degraded=bool(done.summary["degraded"]) and done.rc != 0 and not interrupted,
            pid=None,
        )
        questions = done.summary["questions"]
        if not interrupted and questions is not None:
            state["last_questions"] = questions
            state["last_spend_usd"] = done.summary["spend_usd"]
            state["questions_total"] = int(state.get("questions_total", 0)) + questions
            state["spend_total"] = round(float(state.get("spend_total", 0.0)) + (done.summary["spend_usd"] or 0.0), 4)
        if done.rc == 0 and not interrupted and done.run.reason is None:
            state["last_ok_finished"] = store.iso(done.at)

    def _outcome(
        self, wf: Workflow, run: _Run, rc_value: int, summary: dict[str, Any]
    ) -> tuple[str | None, dict[str, str] | None]:
        """What the run's end means: ``(error text, network-blip details)``, and the blip streak updated.

        A blip is a run the bot itself SKIPPED (exit 0 plus the ``TRANSIENT_NETWORK_SKIP`` marker). A
        timeout, a stop or a non-zero exit is something else whatever the log says, so none of them
        counts as one. A stop says nothing about the network, so the streak is left as it was; any
        other run, well or badly, reached the platform and ends the streak.
        """
        state = self._wstate(wf)
        if run.reason == "shutdown":
            state["handled_slot"] = store.iso(run.prev_handled)  # the next start repeats this slot
            state["last_transient"] = False
            return "stopped by SIGTERM (scheduler shutdown)", None
        transient = summary["transient"] if rc_value == 0 and run.reason is None else None
        state["last_transient"] = transient is not None
        if transient is not None:
            streak = int(state.get("transient_streak", 0)) + 1
            state["transient_streak"] = streak
            error = (
                f"transient network failure at {transient['stage']} ({transient['error']}), "
                f"{streak} in a row; retrying next slot"
            )
            return error[:SUMMARY_MAX_CHARS], transient
        state["transient_streak"] = 0
        if run.reason == "timeout":
            return f"timeout after {wf.run_timeout_s // 60}m", None
        if rc_value != 0:
            note = " (published with degradation events)" if summary["degraded"] else ""
            return f"exit {rc_value}{note}: {summary['last_line']}"[:SUMMARY_MAX_CHARS], None
        return None, None

    def _finish(self, wf: Workflow, run: _Run, rc: int | None, now: datetime) -> None:
        # The leader is gone but a grandchild (a browser, a helper) may not be, and SIGKILL to the group
        # only lands while some member lives, so send it now, whatever the exit reason was.
        self._signal_group(run.proc, signal.SIGKILL)
        run.log_handle.close()
        summary = store.summarize_log(run.log_path)
        state = self._wstate(wf)
        rc_value = rc if rc is not None else -1
        error, transient = self._outcome(wf, run, rc_value, summary)
        if transient is not None:
            # A blip is not an outcome of the workflow, so last_rc, last_error and last_finished keep
            # describing the last REAL run: a 401 followed by a DNS blip is still a failing workflow.
            state.update(last_transient_finished=store.iso(now), transient_note=error, pid=None)
        else:
            self._record_real_run(wf, _Finished(run, rc_value, error, summary, now))
            self._record_quality(wf, store.scan_quality(run.log_path))
        self._save_state()
        rt = self._rt[wf.name]
        rt.run = None
        logger.info("%s: run finished rc=%d%s", wf.name, rc_value, f" ({error})" if error else "")
        self._prune()
        if rt.pending and not self._stopping:
            rt.pending = False
            self._start(wf, now, latest_slot(wf.slots, now))

    def _record_quality(self, wf: Workflow, quality: dict[str, Any]) -> None:
        """Fold one finished run's quality markers into the workflow's persisted state.

        Each fact changes only when the run produced evidence about it: a run with no question leaves
        the survival streak and the research verdict as they were, and a run whose roster check could
        not read the model list leaves the last known swaps in place.
        """
        state = self._wstate(wf)
        good_num, good_den = HEALTHY_SURVIVAL
        for survived, configured in quality["survival"]:
            low = configured > 0 and survived * good_den < configured * good_num
            state["low_survival_streak"] = int(state.get("low_survival_streak", 0)) + 1 if low else 0
            state["last_survival"] = f"{survived}/{configured}"
        if quality["primary"]:
            note = research_note(quality["primary"])
            state["research_down"] = note is not None
            state["research_note"] = note
            for legacy in ("research_down_provider", "research_down_statuses"):
                state.pop(legacy, None)
        if quality["roster_checked"]:
            state["roster_swaps"] = list(quality["roster_swaps"])
        # get(): a quality dict from before the tournament set existed has no such key.
        if (fallback := quality.get("tournament_fallback")) is not None:
            state["tournament_fallback"] = fallback

    def _keyed_reasons(self, wf: Workflow) -> list[tuple[str, str]]:
        """``(kind, text)`` for each reason this workflow's runs are worse than they look, in
        ``_REASON_ORDER``; each reason alone makes it AMBER."""
        state = self._wstate(wf)
        reasons: list[tuple[str, str]] = []
        streak = int(state.get("low_survival_streak", 0))
        if streak >= LOW_SURVIVAL_AMBER_STREAK:
            reasons.append(("survival", f"forecasters {state.get('last_survival')} on {streak} questions in a row"))
        if state.get("roster_swaps"):
            reasons.append(("roster", f"free roster swapped {','.join(state['roster_swaps'])}"))
        if state.get("tournament_fallback"):
            reasons.append(("tournament", f"season discovery {state['tournament_fallback']} only"))
        if state.get("research_down"):
            note = state.get("research_note")
            if not note:  # state written before research_note existed
                statuses = state.get("research_down_statuses") or "errored"
                note = f"research down ({state.get('research_down_provider')} {statuses} all run)"
            reasons.append(("research", note))
        return reasons

    def _quality_reasons(self, wf: Workflow) -> list[str]:
        return [text for _, text in self._keyed_reasons(wf)]

    def _kill_orphans(self) -> None:
        """A run left behind by a scheduler that died hard is killed, so two never overlap."""
        for wf in self.workflows:
            state = self._wstate(wf)
            pid = state.get("pid")
            if not isinstance(pid, int) or pid <= 1:
                continue
            try:
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                cmdline = b""
            if b"main.py" in cmdline:
                logger.warning("%s: killing orphaned run pid %d from a previous scheduler", wf.name, pid)
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(pid, sig)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(2 if sig == signal.SIGTERM else 0)
            state["pid"] = None
            state["handled_slot"] = state.get("handled_slot") if state.get("last_finished") else None
        self._save_state()

    def _prune(self) -> None:
        for wf in self.workflows:
            store.prune_old(self.run_dir(wf), suffix=".log")
        store.prune_work(self.work_dir)

    # ---- heartbeat and status -----------------------------------------------------------------
    def _beat(self, now: datetime) -> None:
        self._last_beat = now
        self._dirty = True  # status.json carries this heartbeat, so it is rewritten with it
        store.write_text_atomic(self.heartbeat_path, f"{_epoch(now)}\n")

    def _health(self, wf: Workflow) -> str:
        """green, amber (2 or 3 blips in a row, or a run-quality reason) or red (4 blips in a row, or the
        last run really failed)."""
        state = self._wstate(wf)
        streak = int(state.get("transient_streak", 0))
        failed = state.get("last_rc") not in (None, 0) and not state.get("last_interrupted")
        if streak >= TRANSIENT_RED_STREAK or failed:
            return "red"
        return "amber" if streak >= TRANSIENT_AMBER_STREAK or self._quality_reasons(wf) else "green"

    def _live_workflows(self) -> list[Workflow]:
        """Workflows that would run at their next slot: enabled and holding their gate keys."""
        return [
            wf
            for wf in self.workflows
            if envmod.workflow_enabled(wf, self.environ) and not envmod.workflow_missing(wf, self.environ)
        ]

    def _program_health(self) -> str:
        if envmod.program_missing(self.environ):
            return "waiting"
        order = {"green": 0, "amber": 1, "red": 2}
        return max((self._health(wf) for wf in self._live_workflows()), key=order.__getitem__, default="green")

    def _workflow_view(self, wf: Workflow, now: datetime) -> dict[str, Any]:
        state = self._wstate(wf)
        enabled = envmod.workflow_enabled(wf, self.environ)
        return {
            "enabled": enabled,
            "configured": not envmod.workflow_missing(wf, self.environ),
            "next_slot": store.iso(next_slot(wf.slots, now)) if enabled else None,
            "last_started": state.get("last_started"),
            "last_finished": state.get("last_finished"),
            "last_rc": state.get("last_rc"),
            "questions_forecast": int(state.get("questions_total", 0)),
            "spend_usd": round(float(state.get("spend_total", 0.0)), 4),
            "error": state.get("last_error"),
            "running": self._rt[wf.name].run is not None,
            "last_questions": state.get("last_questions"),
            "last_spend_usd": state.get("last_spend_usd"),
            "degraded": bool(state.get("last_degraded", False)),
            "transient": bool(state.get("last_transient", False)),
            "transient_streak": int(state.get("transient_streak", 0)),
            "transient_note": state.get("transient_note") if state.get("last_transient") else None,
            "health": self._health(wf),
            "low_survival_streak": int(state.get("low_survival_streak", 0)),
            "last_survival": state.get("last_survival"),
            "research_down": bool(state.get("research_down", False)),
            "roster_swaps": list(state.get("roster_swaps") or []),
            "quality_reasons": self._quality_reasons(wf),
        }

    def _stuck_workflow(self) -> tuple[datetime, Workflow] | None:
        """The LIVE workflow in a red blip streak whose blip finished most recently, if any.

        A workflow the operator has since disabled, or whose keys are gone, is not stuck, it is off: its
        old streak must not keep the summary RED and ``last_run.ok`` false. The streak is kept in the
        state, so re-enabling it brings the red back until a real run ends it.
        """
        stuck: list[tuple[datetime, Workflow]] = []
        for wf in self._live_workflows():
            state = self._wstate(wf)
            finished = store.parse_iso(state.get("last_transient_finished"))
            if finished is not None and int(state.get("transient_streak", 0)) >= TRANSIENT_RED_STREAK:
                stuck.append((finished, wf))
        return max(stuck, key=lambda item: item[0]) if stuck else None

    def _last_run(self) -> dict[str, Any] | None:
        """The run the dashboard judges.

        Normally the real run that finished last, whose ``ok`` and ``error`` a blip never changes. But a
        workflow in a red blip streak (four or more) is shown instead, with ``ok: false``, even if it has
        never had a real run, so another workflow's clean run cannot hide an outage from a reader that
        looks at this one field. ``transient`` says the most recent finished run was a blip.
        """
        stuck = self._stuck_workflow()
        if stuck is not None:
            finished, wf = stuck
            state = self._wstate(wf)
            return {
                "kind": wf.name,
                "ok": False,
                "finished": _epoch(finished),
                "error": f"{state.get('transient_note')}; {BLIP_HOST_HINT}",
                "rc": state.get("last_rc"),
                "degraded": False,
                "transient": True,
            }
        finished_runs: list[tuple[datetime, Workflow]] = []
        for wf in self.workflows:
            state = self._wstate(wf)
            finished = store.parse_iso(state.get("last_finished"))
            if finished is not None and not state.get("last_interrupted"):
                finished_runs.append((finished, wf))
        if not finished_runs:
            return None
        finished, wf = max(finished_runs, key=lambda item: item[0])
        state = self._wstate(wf)
        return {
            "kind": wf.name,
            "ok": state.get("last_rc") == 0,
            "finished": _epoch(finished),
            "error": state.get("last_error"),
            "rc": state.get("last_rc"),
            "degraded": bool(state.get("last_degraded", False)),
            "transient": bool(state.get("last_transient", False)),
        }

    def _last_ok(self) -> int | None:
        stamps = [store.parse_iso(self._wstate(wf).get("last_ok_finished")) for wf in self.workflows]
        latest = max((s for s in stamps if s is not None), default=None)
        return _epoch(latest)

    def _health_prefix(self) -> str:
        """``AMBER: `` / ``RED: `` and the run-quality reasons, which go first so the 200-character cap
        cuts the routine parts of the summary, never the why."""
        health = self._program_health()
        if health not in ("amber", "red"):
            return ""
        # Ordered by kind across workflows, and one line per identical reason naming every workflow it
        # holds for, so a standing research outage takes one slot, last, and never hides a new reason.
        grouped: dict[tuple[str, str], list[str]] = {}
        for wf in self._live_workflows():
            for kind, text in self._keyed_reasons(wf):
                grouped.setdefault((kind, text), []).append(wf.name)
        ordered = sorted(grouped.items(), key=lambda item: _REASON_ORDER.index(item[0][0]))
        reasons = [f"{'+'.join(names)} {text}" for (_, text), names in ordered]
        return f"{health.upper()}: " + ("; ".join(reasons) + ". " if reasons else "")

    def _summary(self, now: datetime, *, stopped: bool) -> str:
        if stopped:
            return "stopped"
        missing = envmod.program_missing(self.environ)
        if missing:
            return f"not configured: missing {', '.join(missing)}; idling, checked again each slot"
        parts = []
        for wf in self.workflows:
            view = self._workflow_view(wf, now)
            if not view["enabled"]:
                parts.append(f"{wf.name} off")
            elif not view["configured"]:
                parts.append(f"{wf.name} not configured")
            elif view["running"]:
                parts.append(f"{wf.name} running")
            elif view["transient"]:  # before the "no run yet" case: a blip is a run that has happened
                parts.append(f"{wf.name} network blip x{view['transient_streak']}")
            elif view["last_rc"] is None:
                parts.append(f"{wf.name} waiting for its slot")
            else:
                parts.append(f"{wf.name} rc={view['last_rc']} {view['questions_forecast']} q")
        prefix = self._health_prefix()
        stuck = self._stuck_workflow()
        if stuck is not None:
            streak = int(self._wstate(stuck[1]).get("transient_streak", 0))
            prefix = f"RED: network blips x{streak}; {BLIP_HOST_HINT}. "
        return (prefix + "; ".join(parts))[:SUMMARY_MAX_CHARS]

    def status(self, now: datetime, *, stopped: bool = False) -> dict[str, Any]:
        """The status.json payload: the launcher's schema plus the fields kira-earnings reads."""
        missing = envmod.program_missing(self.environ)
        return {
            "schema": 1,
            "updated_at": store.iso(now),
            "summary": self._summary(now, stopped=stopped),
            "configured": not missing,
            "missing": missing,
            "mode": envmod.effective_mode(self.environ),
            "workflows": {wf.name: self._workflow_view(wf, now) for wf in self.workflows},
            "heartbeat": _epoch(self._last_beat),
            "started": _epoch(self.started_at),
            "last_run": self._last_run(),
            "last_ok": self._last_ok(),
            "health": self._program_health(),
            "transient_streak": max(
                (int(self._wstate(wf).get("transient_streak", 0)) for wf in self._live_workflows()), default=0
            ),
        }

    def _write_status(self, now: datetime, *, stopped: bool = False) -> None:
        store.write_json_atomic(self.status_path, self.status(now, stopped=stopped))
        self._last_status = now
        self._dirty = False


def main() -> int:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)s kira_scheduler: %(message)s"
    )
    data = os.environ.get("KIRA_EARN_DATA")
    if not data:
        logger.error("KIRA_EARN_DATA is not set; kira-earn provides it")
        return 2
    app = Path(os.environ.get("KIRA_EARN_APP") or Path(__file__).resolve().parent.parent)
    scheduler = Scheduler(environ=os.environ, data_dir=Path(data), app_dir=app)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: scheduler.request_stop())
    scheduler.run()
    return 0
