#!/usr/bin/env python3
"""Acquire one GPU session. Only the coordinator runs the Colab CLI."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
import uuid

from poll import DEFAULT, Race


async def cli(path, *args, timeout=30):
    """Keep raw output and authorization details out of the run record."""
    env = dict(os.environ, COLAB_CLI_ASSIGN_RETRIES="0", COLAB_CLI_REQUEST_TIMEOUT="120",
               NO_COLOR="1", COLUMNS="240")
    try:
        proc = await asyncio.create_subprocess_exec(
            "colab", "--config", str(path), *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=env, start_new_session=True,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
            return None, ""
        return proc.returncode, output.decode(errors="replace")
    except OSError:
        return None, ""


def inventory(code, text):
    """Read named and [?] server assignments. Fail closed on unknown output."""
    if code != 0:
        return None
    notices = ("[colab] Pruned ", "[colab] Notice: ", "[colab] A new version of Colab CLI",
               "[colab] Run '", "[colab] You can run 'colab update",
               "[colab] To silence this check,")
    lines = [s for s in text.splitlines() if s.strip() and not s.startswith(notices)]
    if lines == ["[colab] No active sessions found on server."]:
        return {}
    rows = {}
    for line in lines:
        m = re.fullmatch(r"\[([^]]+)\] ([^\s|]+) \| Hardware: .+ \| Shape: .+ \| Variant: .+", line)
        if not m or m[2] in rows:
            return None
        rows[m[2]] = m[1]
    return rows or None


async def sessions(path):
    return inventory(*await cli(path, "sessions"))


def classify(code, text):
    """Return only the outcome and status. CLI 0.8.1 translates some HTTP errors."""
    if code == 0 and "[colab] Session READY." in text.splitlines():
        return "ready", None
    if code in (None, 0):
        return "uncertain", None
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
            r"Unauthorized|Forbidden|invalid_grant|No such option|Invalid value|insufficient compute units",
            text, re.I):
        return "fatal", status
    return "uncertain", status


class Coordinator:
    def __init__(self, directory, config, local):
        self.directory = directory
        self.routes = config["routes"]
        self.race = Race(config)
        self.local = local
        self.inventory_s = None
        self.prefix = "cg-" + uuid.uuid4().hex[:16]
        self.jobs = {}
        self.released = []
        self.tasks = set()
        self.cancelled = False
        self.start = time.monotonic()

    def elapsed(self):
        return round(time.monotonic() - self.start, 3)

    def save(self, done=False):
        r = self.race
        report = dict(mode="local" if self.local else "agents", inventory_s=self.inventory_s,
                      winner=self.jobs.get(r.winner), starts=r.starts, stop=r.stop_reason,
                      pending=list(r.active), review=r.review, released=self.released,
                      elapsed_s=self.elapsed(), done=done)
        state = dict(report, workers=list(r.route), baseline=sorted(r.baseline),
                     jobs=self.jobs, events=r.log, deadline_s=r.p["deadline_s"])
        tmp = self.directory / "state.tmp"
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(self.directory / "state.json")
        return report

    async def request(self, n):
        job = self.jobs[n]
        route = self.routes[job["route"]]
        args = ["new", "-s", job["session"], "--gpu", route["gpu"]]
        if route["high_mem"]:
            args.append("--high-mem")
        started = self.elapsed()
        code, text = await cli(job["config"], *args, timeout=150)
        received = self.elapsed()
        kind, status = classify(code, text)
        event = dict(attempt=n, result=kind, http_status=status,
                     request_s=round(received - started, 3))
        if kind == "throttle":
            retry = re.search(r"(?im)^Retry-After:\s*(\d+)\s*$", text)
            if retry:
                event["retry_after_s"] = int(retry[1])
        self.results.put_nowait((received, event))

    def launch(self, grant):
        n, w = grant["attempt"], grant["worker"]
        if not self.local:
            (self.directory / f"request-{w}").unlink(missing_ok=True)
        self.jobs[n] = dict(session=f"{self.prefix}-{n}", worker=w, route=grant["route"],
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
                or endpoint in self.race.baseline or self.race.owned.get(endpoint) != n
                or n == self.race.winner):
            return False
        code, _ = await cli(path, "stop", "-s", endpoint)
        after = await sessions(path)
        return code == 0 and after is not None and endpoint not in after

    async def receive(self, t, event):
        r = self.race
        n, kind = event["attempt"], event["result"]
        job = self.jobs[n]
        if kind == "ready" or r.stop_reason:
            (self.directory / "stop").touch()
        if kind in ("ready", "uncertain", "transient", "refused"):
            lookup = self.elapsed()
            rows = await sessions(job["config"])
            event["lookup_s"] = round(self.elapsed() - lookup, 3)
            matches = [ep for ep, name in (rows or {}).items() if name == job["session"]]
            if len(matches) == 1:
                if kind != "ready":
                    t = self.elapsed()  # Only the lookup confirmed this allocation.
                job["endpoint"] = matches[0]
                job["received_s"] = t
                event.update(result="ready", endpoint=matches[0], owned=True)
            elif kind in ("transient", "refused"):
                clean = rows is not None and not (
                    set(rows) - r.baseline - set(r.owned)
                )
                if not clean:
                    event["result"] = "uncertain"
                else:
                    event["reconciled"] = True
        if self.cancelled or (self.directory / "cancel").exists():
            r.freeze(t, "user")
        if t >= r.p["deadline_s"]:
            r.freeze(t, "deadline")
        r.event(t, event)
        if r.winner == n:
            job["verified_s"] = self.elapsed()
        if r.stop_reason:
            (self.directory / "stop").touch()
        report = self.save()
        if r.winner == n:
            print(json.dumps(report), flush=True)
        if r.log[-1]["action"] == "release_intent":
            if await self.release(n):
                self.released.append(n)
            else:
                r.review.append(n)
            self.save()

    async def run(self):
        self.results = asyncio.Queue()
        r = self.race
        self.directory.mkdir(mode=0o700)
        self.save()  # Workers can queue during inventory. Dispatch still requires a baseline.
        base = await sessions(self.directory / "inventory.json")
        self.inventory_s = self.elapsed()
        if base is None:
            r.freeze(self.elapsed(), "inventory_failed")
        else:
            r.baseline = set(base)
        self.save()
        while not r.stop_reason or r.active:
            if self.cancelled or (self.directory / "cancel").exists():
                r.freeze(self.elapsed(), "user")
            if not self.results.empty():
                await self.receive(*self.results.get_nowait())
                continue
            available = None if self.local else {
                w for w in r.route if (self.directory / f"request-{w}").exists()
            }
            grant = r.dispatch(self.elapsed(), available)
            if grant:
                self.launch(grant)
            if r.stop_reason:
                (self.directory / "stop").touch()
                if not r.active:
                    break
            try:
                item = await asyncio.wait_for(self.results.get(), 0.2)
            except asyncio.TimeoutError:
                continue
            await self.receive(*item)
        (self.directory / "stop").touch()
        print(json.dumps(self.save(done=True)), flush=True)
        return 2 if r.review else (0 if r.winner else 1)


def worker(directory, number):
    """Submit at most one outstanding request. The coordinator owns all subprocesses."""
    path = directory / "state.json"
    until = time.monotonic() + 30
    while not path.exists():
        if time.monotonic() >= until:
            raise SystemExit("Coordinator did not publish state.json within 30 seconds")
        time.sleep(0.1)
    state = json.loads(path.read_text())
    if state["mode"] != "agents":
        raise SystemExit("A local coordinator does not accept external workers")
    if number not in state["workers"]:
        raise ValueError("Unknown worker ID")
    end = time.monotonic() + state["deadline_s"]
    request = directory / f"request-{number}"
    while time.monotonic() < end and not (directory / "stop").exists():
        if not request.exists():
            request.touch()
        time.sleep(0.2)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    start = subs.add_parser("start", help="Start a live, potentially billable run")
    start.add_argument("--config", type=Path, default=DEFAULT)
    start.add_argument("--local", action="store_true", help="Schedule all IDs without waiting for subagents")
    join = subs.add_parser("worker")
    join.add_argument("--id", type=int, required=True)
    for sub in (start, join, subs.add_parser("cancel")):
        sub.add_argument("--run-dir", required=True, type=Path)
    args = parser.parse_args()
    directory = args.run_dir.absolute()
    if args.command == "worker":
        return worker(directory, args.id)
    if args.command == "cancel":
        (directory / "cancel").touch()
        return 0
    controller = Coordinator(directory, json.loads(args.config.read_text()), args.local)

    def cancel(*_):
        controller.cancelled = True

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    return asyncio.run(controller.run())


if __name__ == "__main__":
    sys.exit(main())
