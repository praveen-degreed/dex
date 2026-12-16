"""Run `claude -p` as a subprocess, stream its events, and enforce a timeout and a stop."""
import datetime
import re
import subprocess
import threading

from . import config, progress, state


class Stopped(Exception):
    """The run was stopped on purpose (the `stop` command)."""


class BudgetExceeded(Exception):
    """The run hit its --max-budget-usd cap (a soft cap: checked between model turns, so it can overshoot by one turn)."""

    def __init__(self, cost):
        super().__init__(f"job budget exceeded after ${cost:.2f}")
        self.cost = cost


class UsageLimit(Exception):
    """The Claude account behind this run has reached its usage or rate limit (the run could not start or was cut off)."""

    def __init__(self, text, reset=None):
        super().__init__("usage limit reached")
        self.text, self.reset = text, reset  # the raw error text, and when the limit resets (a datetime) if the message said


# What a limit message looks like is not documented, so this is deliberately broad. It is only applied to a run that FAILED.
LIMIT = re.compile(r"usage limit|hit your (usage )?limit|limit reached|reached (your |the )?(usage |rate )?limit|rate[ _-]?limit|too many requests|"
                   r"\b429\b|quota|credit balance is too low|out of (extra )?usage|resets? (at|in|on)\b|overloaded_error", re.I)
EPOCH = re.compile(r"limit reached\|(\d{9,11})", re.I)  # the older "Claude AI usage limit reached|<epoch>" form


def limit_reset(text):
    """When the limit resets, if the message says (an epoch after '|'); else None."""
    m = EPOCH.search(text or "")
    return datetime.datetime.fromtimestamp(int(m.group(1))) if m else None


def run_claude(args, cwd, env, raw_path, err_path, key=None, timeout=None, stop_key=None, label="review"):
    """Stream a run. `key` updates a job's live progress; `stop_key` ((channel, thread_ts)) lets `stop` kill it.

    Returns the final `result` event. Raises Stopped, or RuntimeError on timeout, a non-zero exit or an error result.
    """
    timeout = timeout or config.TIMEOUT_S
    timed_out, was_stopped, result = threading.Event(), False, None
    with err_path.open("w") as err:
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=err, text=True)
        if stop_key is not None:
            with state.lock:
                state.procs[stop_key] = proc
        timer = threading.Timer(timeout, lambda: (timed_out.set(), proc.kill()))
        timer.start()
        try:
            with raw_path.open("w") as raw:
                for line in proc.stdout:
                    raw.write(line)
                    ev = progress.track(key, line)
                    if ev and ev.get("type") == "result":
                        result = ev
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()  # avoid leaking a file descriptor per run
            if stop_key is not None:
                with state.lock:
                    state.procs.pop(stop_key, None)
                    was_stopped = stop_key in state.stopped
                    state.stopped.discard(stop_key)
    if was_stopped:
        raise Stopped()
    if timed_out.is_set():
        raise RuntimeError(f"{label} timed out after {timeout // 60} min")
    if key is not None and result is not None:
        state.reconcile(key, result.get("usage"))
    if result is not None and result.get("subtype") == "error_max_budget_usd":
        raise BudgetExceeded(result.get("total_cost_usd") or 0.0)
    if proc.returncode != 0 or result is None or result.get("is_error"):
        tail = err_path.read_text()[-300:].strip()
        said = " ".join(str(x) for x in ((result or {}).get("result"), (result or {}).get("error"), tail) if x)  # a limit message is in the result text
        if LIMIT.search(said):
            raise UsageLimit(said[:600], limit_reset(said))
        raise RuntimeError(f"claude exited {proc.returncode}" + (f": {said[:400]}" if said else ""))
    return result
