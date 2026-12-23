#!/usr/bin/env python3
"""Maintain a bounded two-stage keep-alive lease on an acquired Colab GPU session."""
import argparse
import asyncio
import contextlib
from datetime import datetime
import json
import os
from pathlib import Path
from random import Random
import re
import signal
import sys
import time
import uuid

from acquire import inventory, require_cli, resolve_cli
from poll import DEFAULT, positive

HOLD_KEYS = frozenset({
    "mode", "ttl_s", "grace_s", "interval_s", "jitter_s",
    "probe_timeout_s", "max_consecutive_failures", "on_expire", "skip_if_busy",
})
AUTH_FATAL_RE = re.compile(
    r"\bHTTP 40[13]\b|Unauthorized|Forbidden|invalid_grant|"
    r"To authorize colab-cli|Enter the authorization code|EOFError",
    re.I,
)


def nonnegative(x):
    return type(x) is int and x >= 0


def parse_hold(config):
    """Validate the hold policy section before touching the run directory or Colab."""
    if not isinstance(config, dict) or not isinstance(config.get("hold"), dict):
        raise ValueError("hold must be an object")
    h = config["hold"]
    if set(h) != HOLD_KEYS:
        raise ValueError("hold must contain only the documented policy keys")
    if h["mode"] not in ("exec", "status"):
        raise ValueError("hold.mode must be 'exec' or 'status'")
    if h["on_expire"] not in ("release", "stop_probe"):
        raise ValueError("hold.on_expire must be 'release' or 'stop_probe'")
    for key in ("ttl_s", "interval_s", "probe_timeout_s", "max_consecutive_failures"):
        if not positive(h[key]):
            raise ValueError(f"hold.{key}")
    for key in ("grace_s", "jitter_s"):
        if not nonnegative(h[key]):
            raise ValueError(f"hold.{key}")
    if h["jitter_s"] >= h["interval_s"]:
        raise ValueError("hold.jitter_s must be smaller than hold.interval_s")
    if type(h["skip_if_busy"]) is not bool:
        raise ValueError("hold.skip_if_busy")
    return dict(h)


def load_hold(path, parser, overrides=None):
    try:
        raw = path.read_text()
    except OSError:
        parser.error("Invalid configuration: could not read configuration file.")
    try:
        config = json.loads(raw)
        if overrides:
            if not isinstance(config, dict) or not isinstance(config.get("hold"), dict):
                raise ValueError("hold must be an object")
            merged = dict(config["hold"])
            for key, value in overrides.items():
                if value is not None:
                    merged[key] = value
            config = dict(config, hold=merged)
        return parse_hold(config)
    except (KeyError, TypeError, ValueError) as exc:
        parser.error(f"Invalid configuration: {exc}")


def read_session_entry(config_path, session_name):
    """Read-only lookup of a session entry from the caller's CLI config."""
    try:
        raw = json.loads(Path(config_path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    entry = raw.get(session_name)
    if not isinstance(entry, dict):
        return None
    endpoint = entry.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None
    return dict(entry)


def parse_last_execution_ts(last_execution):
    """Parse colab-cli's local timestamp string from last_execution[2]."""
    if not isinstance(last_execution, (list, tuple)) or len(last_execution) < 3:
        return None
    stamp = last_execution[2]
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        return datetime.strptime(stamp.strip(), "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def write_private_json(path, data):
    """Atomically write an owner-only (0o600) JSON file."""
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    tmp.replace(path)


def create_exclusive_json(path, data):
    """Atomically create a new 0o600 JSON file; raise FileExistsError if it exists."""
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
        os.link(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def sync_probe_config(src_path, dst_path, session_name):
    """Copy only the target session to an isolated 0o600 probe config.

    Never writes to src_path. Preserves a fresher refreshed proxy token in dst_path
    when it still refers to the same endpoint and kernel_id.
    """
    entry = read_session_entry(src_path, session_name)
    if entry is None:
        return None
    probe_entry = dict(entry, running=None)
    existing = read_session_entry(dst_path, session_name) if dst_path.exists() else None
    if (existing
            and existing.get("endpoint") == probe_entry.get("endpoint")
            and existing.get("kernel_id") == probe_entry.get("kernel_id")):
        old_exp = probe_entry.get("token_expires_at") or ""
        cur_exp = existing.get("token_expires_at") or ""
        if cur_exp > old_exp and existing.get("token"):
            probe_entry["token"] = existing["token"]
            probe_entry["url"] = existing.get("url", probe_entry.get("url"))
            probe_entry["token_expires_at"] = cur_exp
    write_private_json(dst_path, {session_name: probe_entry})
    return probe_entry


def process_group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


async def terminate_process_group(proc, term_grace):
    """Terminate the entire process group with SIGTERM, then SIGKILL any survivors."""
    pgid = proc.pid
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, term_grace)
    while True:
        if proc.returncode is None:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), min(0.05, remaining))
        if proc.returncode is not None and not process_group_alive(pgid):
            break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.02)
    if proc.returncode is None or process_group_alive(pgid):
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(pgid, signal.SIGKILL)
    if proc.returncode is None:
        await proc.wait()


async def run_cli(path, *args, input_text=None, timeout=30, term_grace=2.0):
    """Run colab CLI with separate stdout/stderr and full process-group cleanup."""
    try:
        cmd = resolve_cli()
    except ValueError:
        return None, "", "OSERROR"
    env = dict(os.environ, COLAB_CLI_ASSIGN_RETRIES="0", NO_COLOR="1", COLUMNS="240")
    try:
        proc = await asyncio.create_subprocess_exec(
            cmd, "--config", str(path), *args,
            stdin=asyncio.subprocess.PIPE if input_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        payload = input_text.encode() if input_text is not None else None
        try:
            out, err = await asyncio.wait_for(proc.communicate(payload), timeout)
        except asyncio.TimeoutError:
            await terminate_process_group(proc, term_grace)
            return None, "", "TIMEOUT"
        return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
    except OSError:
        return None, "", "OSERROR"


async def query_sessions(path, timeout=30):
    code, out, err = await run_cli(path, "sessions", timeout=timeout)
    return inventory(code, out), f"{out}\n{err}"


def is_auth_error(text):
    return bool(AUTH_FATAL_RE.search(text or ""))


def exit_code_for_stop(stop_reason):
    if stop_reason == "release_unverified":
        return 2
    if stop_reason in ("user_stop", "user_released", "expired_stop_probe",
                       "expired_released", "expired_active"):
        return 0
    return 1


def map_release_outcome(outcome, released_reason):
    if outcome == "released":
        return released_reason
    if outcome == "already_gone":
        return "session_lost"
    if outcome == "auth_failed":
        return "auth_failed"
    return "release_unverified"


class HoldLease:
    """Two-stage bounded keep-alive controller (active -> grace -> guarded expiry)."""

    def __init__(self, directory, session_config, session_name, policy, *, seed=None, tick_s=0.1):
        self.directory = Path(directory)
        self.session_config = Path(session_config)
        self.session_name = session_name
        self.policy = dict(policy)
        self.rng = Random(seed)
        self.tick_s = tick_s
        self.probe_config = self.directory / "probe-cli.json"
        self.control_path = self.directory / "control.json"
        self.pid_path = self.directory / "controller.pid"
        self.endpoint = None
        self.baseline_last_exec = None
        self.caller_active_seen = False
        self.phase = "active"
        self.active_until_s = float(self.policy["ttl_s"])
        self.grace_s = float(self.policy["grace_s"])
        self.expire_at_s = self.active_until_s + self.grace_s
        self.next_probe_s = 0.0
        self.probes_ok = 0
        self.probes_failed = 0
        self.probes_skipped = 0
        self.consecutive_failures = 0
        self.renews = 0
        self.released = False
        self.stop_reason = None
        self.events = []
        self.interrupted = False
        self.start_mono = time.monotonic()

    def elapsed(self):
        return round(time.monotonic() - self.start_mono, 3)

    def wall_now(self):
        return time.time()

    def emit(self, t, action, **data):
        self.events.append(dict(t=t, action=action, **data))

    def next_interval(self):
        base, jitter = self.policy["interval_s"], self.policy["jitter_s"]
        if jitter == 0:
            return float(base)
        return float(self.rng.randint(base - jitter, base + jitter))

    def snapshot(self, done=False):
        """Return a privacy-redacted report omitting tokens, endpoints, paths, and raw output."""
        return dict(
            phase=self.phase,
            mode=self.policy["mode"],
            on_expire=self.policy["on_expire"],
            ttl_s=self.policy["ttl_s"],
            grace_s=self.policy["grace_s"],
            active_until_s=round(self.active_until_s, 3),
            expire_at_s=round(self.expire_at_s, 3),
            elapsed_s=self.elapsed(),
            probes_ok=self.probes_ok,
            probes_failed=self.probes_failed,
            probes_skipped=self.probes_skipped,
            consecutive_failures=self.consecutive_failures,
            renews=self.renews,
            released=self.released,
            stop=self.stop_reason,
            done=done,
            events=self.events,
        )

    def save(self, done=False):
        state = self.snapshot(done=done)
        tmp = self.directory / "hold-state.tmp"
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(self.directory / "hold-state.json")
        return state

    def observe_caller_activity(self):
        entry = read_session_entry(self.session_config, self.session_name)
        if entry is None:
            return None
        if entry.get("running") or entry.get("last_execution") != self.baseline_last_exec:
            self.caller_active_seen = True
        return entry

    def read_control(self):
        if not self.control_path.exists():
            return None
        try:
            data = json.loads(self.control_path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            return None
        return data

    def ack_control(self, req, exit_code):
        ack_path = self.directory / f"ack-{req['id']}.json"
        ack = dict(
            id=req["id"],
            command=req.get("command"),
            exit_code=exit_code,
            phase=self.phase,
            stop=self.stop_reason,
            released=self.released,
            renews=self.renews,
            active_until_s=round(self.active_until_s, 3),
            expire_at_s=round(self.expire_at_s, 3),
        )
        write_private_json(ack_path, ack)
        with contextlib.suppress(OSError):
            self.control_path.unlink()

    def apply_renew(self, t, req):
        add_s = req.get("add_s")
        if not positive(add_s):
            self.ack_control(req, 2)
            return False
        self.renews += 1
        self.active_until_s = max(self.active_until_s, t) + add_s
        self.expire_at_s = self.active_until_s + self.grace_s
        was_grace = self.phase == "grace"
        self.phase = "active"
        cur = read_session_entry(self.session_config, self.session_name)
        if cur is not None:
            self.baseline_last_exec = cur.get("last_execution")
        self.caller_active_seen = False
        if was_grace or self.next_probe_s <= t:
            self.next_probe_s = t + self.next_interval()
        self.emit(t, "renewed", add_s=add_s, active_until_s=round(self.active_until_s, 3),
                  expire_at_s=round(self.expire_at_s, 3))
        print(json.dumps(self.save(done=False)), flush=True)
        self.ack_control(req, 0)
        return True

    async def safe_release(self, *, guard_auto=False):
        """Verify exact (session, endpoint) ownership before stopping and confirm removal.

        When guard_auto is True (automatic expiry), rechecks caller binding, activity,
        and pending control requests immediately after the ownership query before
        issuing a remote stop.
        """
        entry = sync_probe_config(self.session_config, self.probe_config, self.session_name)
        if entry is None or entry.get("endpoint") != self.endpoint:
            return ("unverified", None)
        rows, text = await query_sessions(self.probe_config)
        if is_auth_error(text):
            return ("auth_failed", None)
        if rows is None:
            return ("unverified", None)
        if self.endpoint not in rows:
            return ("already_gone", None)
        if rows.get(self.endpoint) != self.session_name:
            return ("unverified", None)

        if guard_auto:
            if self.interrupted:
                return ("interrupted", None)
            pending_req = self.read_control()
            if pending_req is not None:
                return ("control", pending_req)
            rechecked = self.observe_caller_activity()
            if rechecked is None or rechecked.get("endpoint") != self.endpoint:
                return ("unverified", None)
            if self.caller_active_seen:
                return ("active", None)

        code, _, _ = await run_cli(self.probe_config, "stop", "-s", self.endpoint, timeout=45)
        after, _ = await query_sessions(self.probe_config)
        if code == 0 and after is not None and self.endpoint not in after:
            self.released = True
            return ("released", None)
        return ("unverified", None)

    async def handle_control(self, t, req):
        cmd = req.get("command")
        if cmd == "renew":
            self.apply_renew(t, req)
            return False
        if cmd == "stop":
            if req.get("release"):
                outcome, _ = await self.safe_release(guard_auto=False)
                self.stop_reason = map_release_outcome(outcome, "user_released")
                self.emit(self.elapsed(), "stop_requested", release=True, outcome=outcome)
            else:
                self.stop_reason = "user_stop"
                self.emit(t, "stop_requested", release=False)
            self.ack_control(req, exit_code_for_stop(self.stop_reason))
            return True
        self.ack_control(req, 2)
        return False

    async def run_probe(self):
        t = self.elapsed()
        remaining_active = self.active_until_s - t
        if remaining_active <= 0:
            return

        entry = self.observe_caller_activity()
        if entry is None:
            lookup_budget = self.active_until_s - self.elapsed()
            if lookup_budget <= 0:
                self.emit(self.elapsed(), "probe_stopped_for_grace", duration_s=0.0)
                return
            rows, text = await query_sessions(self.probe_config, timeout=min(30.0, lookup_budget))
            if is_auth_error(text):
                self.stop_reason = "auth_failed"
            elif rows is not None and self.endpoint not in rows:
                self.stop_reason = "session_lost"
            else:
                self.stop_reason = "session_not_found"
            self.emit(t, "probe_aborted", reason=self.stop_reason)
            return

        if self.policy["skip_if_busy"]:
            if entry.get("running"):
                self.probes_skipped += 1
                self.emit(t, "probe_skipped", reason="busy")
                self.next_probe_s = t + self.next_interval()
                return
            last_ts = parse_last_execution_ts(entry.get("last_execution"))
            if last_ts is not None:
                age_s = self.wall_now() - last_ts
                if 0 <= age_s < self.policy["interval_s"]:
                    self.probes_skipped += 1
                    self.emit(t, "probe_skipped", reason="recent_execution")
                    self.next_probe_s = t + max(1.0, self.policy["interval_s"] - age_s)
                    return

        synced = sync_probe_config(self.session_config, self.probe_config, self.session_name)
        if synced is None or synced.get("endpoint") != self.endpoint:
            self.stop_reason = "session_not_found"
            self.emit(t, "probe_aborted", reason=self.stop_reason)
            return

        started = self.elapsed()
        configured_timeout = float(self.policy["probe_timeout_s"])
        bounded_by_window = remaining_active < configured_timeout
        effective_timeout = min(configured_timeout, remaining_active)
        if self.policy["mode"] == "exec":
            inner_timeout = min(20, max(1, int(effective_timeout) - 10)) if effective_timeout > 10 else max(1, int(effective_timeout))
            code, out, err = await run_cli(
                self.probe_config, "exec", "-s", self.session_name,
                "--timeout", str(inner_timeout),
                input_text="print('KA_OK')\n",
                timeout=effective_timeout,
            )
            ok = code == 0 and "KA_OK" in out.splitlines()
        else:
            code, out, err = await run_cli(
                self.probe_config, "status", "-s", self.session_name,
                timeout=effective_timeout,
            )
            ok = code == 0 and self.session_name in out
        duration_s = round(self.elapsed() - started, 3)
        combined = f"{out}\n{err}"

        if ok:
            self.probes_ok += 1
            self.consecutive_failures = 0
            self.emit(self.elapsed(), "probe_ok", duration_s=duration_s)
            self.next_probe_s = self.elapsed() + self.next_interval()
            return

        if code is None and bounded_by_window and self.elapsed() >= self.active_until_s:
            self.emit(self.elapsed(), "probe_stopped_for_grace", duration_s=duration_s)
            return

        if is_auth_error(combined):
            self.probes_failed += 1
            self.stop_reason = "auth_failed"
            self.emit(self.elapsed(), "probe_failed", duration_s=duration_s, reason="auth_failed")
            return

        # Re-sync probe config and bound liveness lookup by remaining active budget.
        lookup_budget = self.active_until_s - self.elapsed()
        if lookup_budget <= 0:
            self.emit(self.elapsed(), "probe_stopped_for_grace", duration_s=duration_s)
            return
        sync_probe_config(self.session_config, self.probe_config, self.session_name)
        lookup_bounded = lookup_budget < 30.0
        rows, sess_text = await query_sessions(self.probe_config, timeout=min(30.0, lookup_budget))
        if rows is None and lookup_bounded and self.elapsed() >= self.active_until_s:
            self.emit(self.elapsed(), "probe_stopped_for_grace", duration_s=round(self.elapsed() - started, 3))
            return
        if is_auth_error(sess_text):
            self.probes_failed += 1
            self.stop_reason = "auth_failed"
            self.emit(self.elapsed(), "probe_failed", duration_s=duration_s, reason="auth_failed")
            return
        if rows is not None and self.endpoint not in rows:
            self.probes_failed += 1
            self.stop_reason = "session_lost"
            self.emit(self.elapsed(), "probe_failed", duration_s=duration_s, reason="session_lost")
            return

        self.probes_failed += 1
        self.consecutive_failures += 1
        reason = "timeout" if code is None else "transient_error"
        self.emit(self.elapsed(), "probe_failed", duration_s=duration_s, reason=reason)
        if self.consecutive_failures >= self.policy["max_consecutive_failures"]:
            self.stop_reason = "probe_failures"
            return
        self.next_probe_s = self.elapsed() + self.next_interval()

    def cleanup_runtime_files(self):
        for suffix in ("", ".lock", ".tmp"):
            target = self.probe_config.with_name(self.probe_config.name + suffix)
            with contextlib.suppress(OSError):
                target.unlink()
        with contextlib.suppress(OSError):
            self.pid_path.unlink()

    async def run(self):
        entry = read_session_entry(self.session_config, self.session_name)
        if entry is None:
            return 2
        self.endpoint = entry["endpoint"]
        self.baseline_last_exec = entry.get("last_execution")
        self.directory.mkdir(mode=0o700)
        try:
            write_private_json(self.pid_path, {"pid": os.getpid()})
            sync_probe_config(self.session_config, self.probe_config, self.session_name)
            rows, text = await query_sessions(self.probe_config)
            if is_auth_error(text):
                self.stop_reason = "auth_failed"
            elif rows is None:
                self.stop_reason = "inventory_failed"
            elif rows.get(self.endpoint) != self.session_name:
                self.stop_reason = "session_not_found"
            if self.stop_reason:
                self.emit(self.elapsed(), "start_failed", reason=self.stop_reason)
                print(json.dumps(self.save(done=True)), flush=True)
                return 1

            self.next_probe_s = self.elapsed() + self.next_interval()
            self.emit(self.elapsed(), "hold_started", active_until_s=round(self.active_until_s, 3),
                      expire_at_s=round(self.expire_at_s, 3))
            print(json.dumps(self.save(done=False)), flush=True)

            while not self.stop_reason:
                t = self.elapsed()
                if self.interrupted:
                    self.stop_reason = "user_stop"
                    self.emit(t, "stop_requested", reason="signal")
                    break

                req = self.read_control()
                if req is not None:
                    should_stop = await self.handle_control(t, req)
                    if should_stop:
                        break
                    continue

                self.observe_caller_activity()

                if self.phase == "active" and t >= self.active_until_s:
                    if self.grace_s > 0:
                        self.phase = "grace"
                        self.emit(t, "enter_grace", expire_at_s=round(self.expire_at_s, 3))
                        print(json.dumps(self.save(done=False)), flush=True)
                        continue
                    self.phase = "grace"

                if self.phase == "grace" and t >= self.expire_at_s:
                    if self.policy["on_expire"] == "stop_probe":
                        self.stop_reason = "expired_stop_probe"
                        self.emit(t, "expired", action_taken="stop_probe")
                        break
                    self.observe_caller_activity()
                    if self.caller_active_seen:
                        self.stop_reason = "expired_active"
                        self.emit(t, "release_skipped", reason="session_active")
                        break
                    outcome, pending_req = await self.safe_release(guard_auto=True)
                    if outcome == "control":
                        should_stop = await self.handle_control(self.elapsed(), pending_req)
                        if should_stop:
                            break
                        continue
                    if outcome == "interrupted":
                        self.stop_reason = "user_stop"
                        self.emit(self.elapsed(), "stop_requested", reason="signal")
                        break
                    if outcome == "active":
                        self.stop_reason = "expired_active"
                        self.emit(self.elapsed(), "release_skipped", reason="session_active")
                        break
                    self.stop_reason = map_release_outcome(outcome, "expired_released")
                    self.emit(self.elapsed(), "expired", action_taken=outcome)
                    break

                if self.phase == "active" and t >= self.next_probe_s:
                    await self.run_probe()
                    self.save(done=False)
                    if self.stop_reason:
                        break
                    continue

                await asyncio.sleep(self.tick_s)

            print(json.dumps(self.save(done=True)), flush=True)
            return exit_code_for_stop(self.stop_reason)
        finally:
            self.cleanup_runtime_files()


def send_control(directory, payload, parser):
    """Send one exclusive control request and wait for controller acknowledgement."""
    if not directory.is_dir():
        parser.error("Run directory does not exist.")
    state_file = directory / "hold-state.json"
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        parser.error("Hold state is unavailable or invalid.")
    if not isinstance(state, dict) or "done" not in state:
        parser.error("Hold state is unavailable or invalid.")
    if state.get("done") is True:
        parser.error("Hold lease is already finished.")

    pid_file = directory / "controller.pid"
    controller_pid = None
    try:
        controller_pid = json.loads(pid_file.read_text()).get("pid")
    except (OSError, ValueError):
        controller_pid = None
    if not positive(controller_pid) or not pid_alive(controller_pid):
        parser.error("Hold controller is not running.")

    req_id = uuid.uuid4().hex
    req = dict(payload, id=req_id)
    control_path = directory / "control.json"
    ack_path = directory / f"ack-{req_id}.json"
    try:
        create_exclusive_json(control_path, req)
    except FileExistsError:
        parser.error("Another control request is already pending.")
    except OSError:
        parser.error("Could not submit control request.")

    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        if ack_path.exists():
            try:
                ack = json.loads(ack_path.read_text())
            except (OSError, ValueError):
                parser.error("Invalid controller acknowledgement.")
            with contextlib.suppress(OSError):
                ack_path.unlink()
            print(json.dumps(ack, indent=2))
            return int(ack.get("exit_code", 2))
        try:
            cur_state = json.loads(state_file.read_text())
        except (OSError, ValueError):
            cur_state = {}
        if cur_state.get("done") is True or not pid_alive(controller_pid):
            # One final check in case the ack was written right before controller exit.
            if ack_path.exists():
                continue
            try:
                if json.loads(control_path.read_text()).get("id") == req_id:
                    control_path.unlink()
            except (OSError, ValueError):
                pass
            parser.error("Hold lease ended before applying the control request.")
        time.sleep(0.05)

    try:
        if json.loads(control_path.read_text()).get("id") == req_id:
            control_path.unlink()
    except (OSError, ValueError):
        pass
    parser.error("Timed out waiting for hold controller acknowledgement.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)

    start = subs.add_parser("start", help="Start a bounded keep-alive lease for one acquired session")
    start.add_argument("--run-dir", required=True, type=Path)
    start.add_argument("--session-config", required=True, type=Path)
    start.add_argument("--session", required=True)
    start.add_argument("--config", type=Path, default=DEFAULT)
    start.add_argument("--mode", choices=("exec", "status"))
    start.add_argument("--on-expire", choices=("release", "stop_probe"))
    start.add_argument("--ttl-s", type=int)
    start.add_argument("--ttl-min", type=int)
    start.add_argument("--grace-s", type=int)
    start.add_argument("--grace-min", type=int)
    start.add_argument("--interval-s", type=int)
    start.add_argument("--jitter-s", type=int)
    start.add_argument("--probe-timeout-s", type=int)
    start.add_argument("--max-consecutive-failures", type=int)
    start.add_argument("--no-skip-if-busy", action="store_true")

    renew = subs.add_parser("renew", help="Extend an active or grace-window hold lease")
    renew.add_argument("--run-dir", required=True, type=Path)
    renew_amt = renew.add_mutually_exclusive_group(required=True)
    renew_amt.add_argument("--add-min", type=int)
    renew_amt.add_argument("--add-s", type=int)

    stop = subs.add_parser("stop", help="Stop an active hold lease and optionally release the GPU")
    stop.add_argument("--run-dir", required=True, type=Path)
    stop.add_argument("--release", action="store_true")

    status = subs.add_parser("status", help="Inspect the redacted hold state offline")
    status.add_argument("--run-dir", required=True, type=Path)

    args = parser.parse_args()
    directory = args.run_dir.absolute()

    if args.command == "status":
        state_file = directory / "hold-state.json"
        try:
            data = json.loads(state_file.read_text())
        except (OSError, ValueError):
            parser.error("Hold state is unavailable or invalid.")
        if not isinstance(data, dict) or "done" not in data or "phase" not in data:
            parser.error("Expected a hold-state.json produced by hold.py start.")
        print(json.dumps(data, indent=2))
        return 0

    if args.command == "stop":
        return send_control(directory, {"command": "stop", "release": bool(args.release)}, parser)

    if args.command == "renew":
        add_s = args.add_s if args.add_s is not None else args.add_min * 60
        if not positive(add_s):
            parser.error("Renewal duration must be a positive integer.")
        return send_control(directory, {"command": "renew", "add_s": add_s}, parser)

    if args.ttl_s is not None and args.ttl_min is not None:
        parser.error("Use only one of --ttl-s and --ttl-min.")
    if args.grace_s is not None and args.grace_min is not None:
        parser.error("Use only one of --grace-s and --grace-min.")

    overrides = {
        "mode": args.mode,
        "on_expire": args.on_expire,
        "ttl_s": args.ttl_s if args.ttl_s is not None else (args.ttl_min * 60 if args.ttl_min is not None else None),
        "grace_s": args.grace_s if args.grace_s is not None else (args.grace_min * 60 if args.grace_min is not None else None),
        "interval_s": args.interval_s,
        "jitter_s": args.jitter_s,
        "probe_timeout_s": args.probe_timeout_s,
        "max_consecutive_failures": args.max_consecutive_failures,
        "skip_if_busy": False if args.no_skip_if_busy else None,
    }
    policy = load_hold(args.config, parser, overrides=overrides)
    if read_session_entry(args.session_config, args.session) is None:
        parser.error("Session not found in --session-config or missing endpoint.")
    require_cli(parser)
    if directory.exists():
        parser.error("Run directory already exists.")

    lease = HoldLease(directory, args.session_config.absolute(), args.session, policy)

    def handle_sig(*_):
        lease.interrupted = True

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)
    return asyncio.run(lease.run())


if __name__ == "__main__":
    sys.exit(main())
