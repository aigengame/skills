#!/usr/bin/env python3
"""Acquire one GPU session. Only the coordinator runs the Colab CLI."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time
import uuid

from poll import DEFAULT, load_race

INVENTORY_ROW_RE = re.compile(
    r"\[([^]]+)\] ([^\s|]+) \| Hardware: .+ \| Shape: .+ \| Variant: (\S+)"
)


class _Inventory(dict):
    """Mapping of endpoint -> label with redacted accelerator count metadata."""

    def __init__(self, *args, gpu_count=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.gpu_count = gpu_count


def resolve_cli():
    """Return the configured Colab CLI executable (COLAB_CLI env var, default 'colab')."""
    raw = os.environ.get("COLAB_CLI")
    if raw is None:
        return "colab"
    cmd = raw.strip()
    if not cmd:
        raise ValueError("COLAB_CLI cannot be empty")
    return cmd


def require_cli(parser):
    """Validate COLAB_CLI and confirm the executable is resolvable before touching state."""
    try:
        cmd = resolve_cli()
    except ValueError as exc:
        parser.error(f"Invalid COLAB_CLI: {exc}.")
    if shutil.which(cmd) is None:
        if "COLAB_CLI" in os.environ:
            parser.error("Colab CLI executable configured by COLAB_CLI was not found or is not executable.")
        parser.error("Colab CLI 'colab' was not found on PATH. Add it to PATH or set COLAB_CLI.")
    return cmd


async def cli(path, *args, timeout=30):
    """Keep raw output and authorization details out of the run record."""
    try:
        cmd = resolve_cli()
    except ValueError:
        return None, "", ""
    env = dict(os.environ, COLAB_CLI_ASSIGN_RETRIES="0", COLAB_CLI_REQUEST_TIMEOUT="120",
               NO_COLOR="1", COLUMNS="240")
    try:
        proc = await asyncio.create_subprocess_exec(
            cmd, "--config", str(path), *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            await proc.wait()
            return None, "", ""
        return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
    except OSError:
        return None, "", ""


def inventory(code, text):
    """Read named and [?] server assignments from stdout. Fail closed on unknown output."""
    if code != 0:
        return None
    notices = ("[colab] Pruned ", "[colab] Notice: ", "[colab] A new version of Colab CLI",
               "[colab] Run '", "[colab] You can run 'colab update",
               "[colab] To silence this check,")
    lines = [s for s in text.splitlines() if s.strip() and not s.startswith(notices)]
    if lines == ["[colab] No active sessions found on server."]:
        return _Inventory(gpu_count=0)
    rows = {}
    gpu_count = 0
    for line in lines:
        m = INVENTORY_ROW_RE.fullmatch(line)
        if not m or m[2] in rows:
            return None
        rows[m[2]] = m[1]
        if m[3].upper() == "GPU":
            gpu_count += 1
    return _Inventory(rows, gpu_count=gpu_count) if rows else None


async def sessions(path):
    code, out, _ = await cli(path, "sessions")
    return inventory(code, out)


def classify(code, out, err=""):
    """Return only the outcome and status. CLI 0.8.1 translates some HTTP errors."""
    if code == 0 and "[colab] Session READY." in out.splitlines():
        return "ready", None
    if code in (None, 0):
        return "uncertain", None
    text = f"{out}\n{err}" if err else out
    match = re.search(r"\bHTTP ([45]\d\d)\b", text)
    status = int(match[1]) if match else None
    if "Allocation refused (precondition failed)" in text or status == 412:
        return "refused", 412
    if "Backend rejected accelerator" in text:
        return "rejected", 400
    if status in (502, 503, 504):
        return "transient", status
    if "Too Many Requests" in text or status == 429:
        return "throttle", 429
    if status in (401, 403) or re.search(
            r"Unauthorized|Forbidden|invalid_grant|No such option|Invalid value|"
            r"insufficient compute units|To authorize colab-cli|"
            r"Enter the authorization code|EOFError",
            text, re.I):
        if status is None:
            if re.search(r"\bUnauthorized\b", text, re.I):
                status = 401
            elif re.search(r"\bForbidden\b", text, re.I):
                status = 403
        return "fatal", status
    return "uncertain", status


class Coordinator:
    def __init__(self, directory, race):
        self.directory = directory
        self.race = race
        self.inventory_s = None
        self.baseline_gpu_count = None
        self.prefix = "cg-" + uuid.uuid4().hex[:16]
        self.jobs = {}
        self.released = []
        self.tasks = set()
        self.cancelled = False
        self.start = time.monotonic()

    def elapsed(self):
        return round(time.monotonic() - self.start, 3)

    def check_cancel(self, t):
        if self.cancelled or (self.directory / "cancel").exists():
            self.race.freeze(t, "user")

    def save(self, done=False):
        r = self.race
        report = dict(inventory_s=self.inventory_s,
                      baseline_count=len(r.baseline),
                      baseline_gpu_count=self.baseline_gpu_count,
                      winner=self.jobs.get(r.winner), starts=r.starts, stop=r.stop_reason,
                      pending=list(r.active), review=r.review, released=self.released,
                      final_inventory=r.final_inventory, elapsed_s=self.elapsed(), done=done)
        state = dict(report, baseline=sorted(r.baseline), jobs=self.jobs, events=r.log)
        tmp = self.directory / "state.tmp"
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(self.directory / "state.json")
        return report

    async def request(self, n):
        job = self.jobs[n]
        route = self.race.routes[job["route"]]
        args = ["new", "-s", job["session"], "--gpu", route["gpu"]]
        if route["high_mem"]:
            args.append("--high-mem")
        started = self.elapsed()
        code, out, err = await cli(job["config"], *args, timeout=150)
        received = self.elapsed()
        kind, status = classify(code, out, err)
        event = dict(attempt=n, result=kind, http_status=status,
                     request_s=round(received - started, 3))
        self.results.put_nowait((received, event))

    def launch(self, grant):
        n = grant["attempt"]
        self.jobs[n] = dict(session=f"{self.prefix}-{n}", slot=grant["slot"], route=grant["route"],
                            config=str(self.directory / f"cli-{n}.json"))
        self.save()  # Record intent before any billable call.
        task = asyncio.create_task(self.request(n))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def release(self, n):
        """Recheck the exact private alias and endpoint before a targeted stop."""
        job = self.jobs[n]
        path, endpoint = job["config"], job["endpoint"]
        current = await sessions(path)
        if (current is None or current.get(endpoint) != job["session"]
                or not self.race.can_release(endpoint, n)):
            return False
        code, _, _ = await cli(path, "stop", "-s", endpoint)
        after = await sessions(path)
        return code == 0 and after is not None and endpoint not in after

    async def receive(self, t, event):
        r = self.race
        n, kind = event["attempt"], event["result"]
        job = self.jobs[n]
        if not event.get("owned") and kind in ("ready", "uncertain"):
            lookup = self.elapsed()
            rows = await sessions(job["config"])
            confirmed = self.elapsed()
            event["lookup_s"] = round(confirmed - lookup, 3)
            matches = [ep for ep, name in (rows or {}).items() if name == job["session"]]
            if len(matches) == 1:
                event.update(result="ready", endpoint=matches[0], owned=True)
                if kind != "ready":
                    # Recovery is a new receipt. Replies that arrived during the
                    # lookup must reach the winner and deadline checks first.
                    self.results.put_nowait((confirmed, event))
                    return
        job["result"] = event["result"]
        if event.get("owned"):
            job.update(endpoint=event["endpoint"], received_s=t)
        self.check_cancel(t)
        if r.is_expired(t):
            r.freeze(t, "deadline")
        decision = r.event(t, event)
        if decision == "keep":
            job["verified_s"] = self.elapsed()
        report = self.save()
        status_part = f" http={event['http_status']}" if event.get("http_status") is not None else ""
        req_part = f" request_s={event['request_s']}" if "request_s" in event else ""
        print(
            f"[colab-gpu] attempt={n} route={job['route']} result={event['result']}"
            f"{status_part}{req_part} elapsed_s={report['elapsed_s']}",
            file=sys.stderr,
            flush=True,
        )
        if decision == "keep":
            print(json.dumps(report), flush=True)
        if decision == "release_intent":
            if await self.release(n):
                self.released.append(n)
            else:
                r.flag_review(n)
            self.save()

    async def reconcile_final(self):
        """Check once after drain whether any unowned or reappearing released session remains."""
        r = self.race
        if (r.starts == 0 or r.stop_reason == "inventory_failed"
                or all(job.get("result") in ("fatal", "rejected") for job in self.jobs.values())):
            r.record_final_inventory(self.elapsed(), "skipped")
            return
        final_rows = await sessions(self.directory / "inventory.json")
        owned_attempts = set(r.owned.values())
        unowned = [n for n, job in sorted(self.jobs.items())
                   if n not in owned_attempts and job.get("result") not in ("fatal", "rejected")]
        if final_rows is None:
            r.record_final_inventory(self.elapsed(), "query_failed", unowned)
            return
        reappeared = [n for n in self.released if self.jobs[n].get("endpoint") in final_rows]
        if reappeared:
            self.released = [n for n in self.released if n not in reappeared]
        reappeared_eps = {self.jobs[n]["endpoint"] for n in reappeared}
        expected_live = {ep for ep, n in r.owned.items()
                         if n not in self.released and n not in reappeared}
        unknown = set(final_rows) - r.baseline - expected_live - reappeared_eps
        if reappeared or unknown:
            flagged = sorted(set(reappeared) | (set(unowned) if unknown else set()))
            r.record_final_inventory(self.elapsed(), "unexpected_sessions", flagged)
            return
        r.record_final_inventory(self.elapsed(), "ok")

    async def run(self):
        self.results = asyncio.Queue()
        r = self.race
        self.directory.mkdir(mode=0o700)
        base = await sessions(self.directory / "inventory.json")
        self.inventory_s = self.elapsed()
        if base is None:
            r.freeze(self.elapsed(), "inventory_failed")
        else:
            r.set_baseline(base)
            self.baseline_gpu_count = getattr(base, "gpu_count", 0 if not base else None)
            if self.baseline_gpu_count:
                print(
                    f"[colab-gpu] baseline_sessions={len(base)} baseline_gpu={self.baseline_gpu_count}",
                    file=sys.stderr,
                    flush=True,
                )
        self.save()
        while not r.stop_reason or r.active:
            self.check_cancel(self.elapsed())
            if not self.results.empty():
                await self.receive(*self.results.get_nowait())
                continue
            grant = r.dispatch(self.elapsed())
            if grant:
                self.launch(grant)
            if r.stop_reason and not r.active:
                break
            try:
                item = await asyncio.wait_for(self.results.get(), 0.2)
            except asyncio.TimeoutError:
                continue
            await self.receive(*item)
        await self.reconcile_final()
        print(json.dumps(self.save(done=True)), flush=True)
        return 2 if r.needs_review else (0 if r.winner else 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    start = subs.add_parser("start", help="Start a live, potentially billable run")
    start.add_argument("--config", type=Path, default=DEFAULT)
    start.add_argument("--order", help="Comma-separated route names overriding policy.order")
    for sub in (start, subs.add_parser("cancel", help="Stop new starts and let pending requests finish")):
        sub.add_argument("--run-dir", required=True, type=Path)
    args = parser.parse_args()
    directory = args.run_dir.absolute()
    if args.command == "cancel":
        if not directory.is_dir():
            parser.error(f"Run directory does not exist: {directory}")
        (directory / "cancel").touch()
        return 0
    race = load_race(args.config, parser, order=args.order)
    require_cli(parser)
    controller = Coordinator(directory, race)

    def cancel(*_):
        controller.cancelled = True

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    return asyncio.run(controller.run())


if __name__ == "__main__":
    sys.exit(main())
