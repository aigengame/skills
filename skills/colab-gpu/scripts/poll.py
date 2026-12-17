#!/usr/bin/env python3
"""Shared scheduling policy. Run this file to preview or replay without Colab."""
import argparse
from collections import Counter, deque
from itertools import groupby
import json
from pathlib import Path
from random import Random
import re

DEFAULT = Path(__file__).resolve().parents[1] / "config.json"


def positive(x):
    return type(x) is int and x > 0


def parse(config):
    routes, p = config["routes"], config["policy"]
    index, seen = {}, set()
    for key, route in routes.items():
        spec = route["gpu"], route["high_mem"]
        if (not isinstance(spec[0], str) or not re.fullmatch("[A-Z][A-Z0-9]*", spec[0])
                or type(spec[1]) is not bool):
            raise ValueError("Invalid GPU request")
        if spec in seen or not route["workers"]:
            raise ValueError("Duplicate request shape or missing workers")
        seen.add(spec)
        for w in route["workers"]:
            if type(w) is not int or w < 0 or w in index:
                raise ValueError("Invalid or repeated worker ID")
            index[w] = key
    if (not index or any(type(w) is not int for w in p["order"])
            or sorted(index) != sorted(p["order"])):
        raise ValueError("Order must contain each worker exactly once")
    for k in ("parallel", "start_gap_s", "same_route_gap_s", "deadline_s",
              "max_starts", "max_global_refusals"):
        if not positive(p[k]):
            raise ValueError(k)
    for k in ("route_wait_s", "refused_wait_s", "throttle_wait_s"):
        lo, hi, cap = p[k]
        if not all(map(positive, (lo, hi, cap))) or not lo <= hi <= cap:
            raise ValueError(k)
    return index, p


class Race:
    """One local coordinator is the only writer. Times are elapsed seconds."""
    def __init__(self, config, baseline=(), seed=None):
        self.route, self.p = parse(config)
        self.queue = deque(self.p["order"])
        self.rng = Random(seed)
        self.baseline = set(baseline)
        self.active, self.owned, self.log = {}, {}, []
        self.last_start = {}
        self.closed = False
        self.unbound_first = False
        self.blocked, self.review = set(), []
        self.cooldown, self.fail = Counter(), Counter()
        self.stop_reason = self.winner = None
        self.starts = self.next_start = self.global_count = 0

    def emit(self, t, action, **data):
        self.log.append(dict(t=t, action=action, **data))

    def freeze(self, t, reason):
        if reason in ("user", "deadline"):
            self.closed = True
        if self.stop_reason is None:
            self.stop_reason = reason
            self.emit(t, "cancel_polling", reason=reason, drain=list(self.active))

    def dispatch(self, t, available=None):
        if t >= self.p["deadline_s"]:
            self.freeze(t, "deadline")
        if self.stop_reason:
            return
        if self.starts >= self.p["max_starts"]:
            if not self.active:
                self.freeze(t, "budget")
            return
        if self.blocked == set(self.route.values()):
            return self.freeze(t, "no_route")
        if t < self.next_start or len(self.active) >= self.p["parallel"]:
            return
        busy = set(self.active.values())
        for _ in range(len(self.queue)):
            worker = self.queue[0]
            self.queue.rotate(-1)
            if available is not None and worker not in available:
                continue
            route = self.route[worker]
            if route in self.blocked or worker in busy or self.cooldown[route] > t:
                continue
            if route in self.last_start and t - self.last_start[route] < self.p["same_route_gap_s"]:
                continue
            self.starts += 1
            self.active[self.starts] = worker
            self.last_start[route] = t
            self.next_start = t + self.p["start_gap_s"]
            self.emit(t, "start", attempt=self.starts, worker=worker, route=route)
            return self.log[-1]

    def delay(self, key, n):
        lo, hi, cap = self.p[key]
        scale = 2 ** min(n - 1, cap.bit_length())
        upper = min(hi * scale, cap)
        lower = min(lo * scale, max(lo, (cap + 1) // 2))
        return self.rng.randint(lower, upper)

    def event(self, t, e):
        kind = e["result"]
        if kind == "cancel":
            self.freeze(t, "user")
            return
        attempt = e["attempt"]
        if not positive(attempt) or attempt not in self.active:
            raise ValueError("Expected one terminal result per issued attempt")
        route = self.route[self.active.pop(attempt)]
        self.emit(t, "result", attempt=attempt, result=kind)
        if kind == "ready":
            # The adapter must establish ownership independently of observed VRAM.
            endpoint = e.get("endpoint")
            if (not isinstance(endpoint, str) or not endpoint.strip() or endpoint in self.baseline
                    or e.get("owned") is not True):
                self.review.append(attempt)
                self.unbound_first = self.winner is None and not self.closed
                self.freeze(t, "ownership_unknown")
            elif endpoint in self.owned:
                self.emit(t, "duplicate_endpoint", attempt=attempt)
            elif self.unbound_first and not self.closed:
                self.review.append(attempt)  # Do not displace an unconfirmed first receipt.
            else:
                self.owned[endpoint] = attempt
                if self.winner is None and not self.closed:
                    self.winner = attempt
                    self.freeze(t, "winner")
                    self.emit(t, "keep", attempt=attempt)
                else:
                    self.emit(t, "release_intent", attempt=attempt)
        elif kind == "uncertain" or (kind == "transient" and e.get("reconciled") is not True):
            self.review.append(attempt)
            self.freeze(t, "reconcile_required")
        elif kind == "fatal":
            self.freeze(t, "fatal")
        elif kind == "rejected":
            self.blocked.add(route)
        elif kind == "transient":
            self.fail[route] += 1
            until = t + self.delay("route_wait_s", self.fail[route])
            self.cooldown[route] = max(self.cooldown[route], until)
            self.emit(t, "route_wait", route=route, until=self.cooldown[route])
        elif kind in ("refused", "throttle"):
            self.global_count += 1
            self.fail[kind] += 1
            pause = self.delay(kind + "_wait_s", self.fail[kind])
            self.next_start = max(self.next_start, t + max(pause, e.get("retry_after_s", 0)))
            self.emit(t, "global_wait", until=self.next_start)
            if self.global_count >= self.p["max_global_refusals"]:
                self.freeze(t, "global_limit")
        else:
            raise ValueError("Unknown event")


def replay(config, trace, seed=0):
    race = Race(config, trace.get("baseline", []), seed)
    cursor = 0
    for t, events in groupby(trace["events"], key=lambda e: e["t"]):
        if type(t) is not int or t < cursor:
            raise ValueError("Events require nondecreasing whole seconds")
        for second in range(cursor, min(t, race.p["deadline_s"])):
            race.dispatch(second)
        if t >= race.p["deadline_s"]:
            race.freeze(race.p["deadline_s"], "deadline")
        for event in events:  # Receive all results before authorizing another start.
            race.event(t, event)
        race.dispatch(t)
        cursor = t + 1
    end = trace.get("end_s", cursor - 1)
    if type(end) is not int or end < cursor - 1:
        raise ValueError("end_s cannot precede the final event")
    for second in range(cursor, min(end, race.p["deadline_s"]) + 1):
        race.dispatch(second)
    return dict(actions=race.log, winner=race.winner, stop=race.stop_reason,
                pending=list(race.active), review=race.review, starts=race.starts)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=DEFAULT)
    ap.add_argument("--replay", type=Path, help="Synthetic JSON event trace")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    config = json.loads(args.config.read_text())
    if args.replay:
        data = replay(config, json.loads(args.replay.read_text()), args.seed)
    else:
        index, p = parse(config)
        data = {"workers_in_priority_order": [{"worker": i, "route": index[i]}
                                              for i in p["order"]], "policy": p}
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
