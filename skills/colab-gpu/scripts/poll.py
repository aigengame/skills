#!/usr/bin/env python3
"""Preview the policy, replay synthetic events, or summarize a recorded run offline."""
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


def parse_order_override(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("order must be a nonempty comma-separated list of route names")
    return [part.strip() for part in value.split(",")]


def parse(config):
    routes, p = config["routes"], config["policy"]
    if not isinstance(routes, dict) or not isinstance(p, dict):
        raise ValueError("routes and policy must be objects")
    seen = set()
    for key, route in routes.items():
        if not key or not isinstance(route, dict) or set(route) != {"gpu", "high_mem"}:
            raise ValueError("Each named route must contain only gpu and high_mem")
        gpu, high_mem = route["gpu"], route["high_mem"]
        if (not isinstance(gpu, str) or not re.fullmatch("[A-Z][A-Z0-9]*", gpu)
                or type(high_mem) is not bool):
            raise ValueError("Invalid GPU request")
        # Colab CLI 0.8.1 ignores --high-mem on L4. Compare effective requests.
        spec = gpu, high_mem and gpu != "L4"
        if spec in seen:
            raise ValueError("Duplicate request shape. Repeat its name in policy.order instead.")
        seen.add(spec)
    order = p["order"]
    if (not isinstance(order, list) or not order
            or any(not isinstance(name, str) or name not in routes for name in order)):
        raise ValueError("policy.order must be a nonempty list of known route names")
    for k in ("parallel", "start_gap_s", "same_route_gap_s", "deadline_s",
              "max_starts", "refused_limit", "throttle_limit"):
        if not positive(p[k]):
            raise ValueError(k)
    for k in ("route_wait_s", "refused_wait_s", "throttle_wait_s"):
        lo, hi, cap = p[k]
        if not all(map(positive, (lo, hi, cap))) or not lo <= hi <= cap:
            raise ValueError(k)
    return tuple(order), p


class Race:
    """One local coordinator is the only writer. Times are elapsed seconds."""
    def __init__(self, config, seed=None):
        self.slots, self.p = parse(config)
        self.routes = config["routes"]
        self.queue = deque(range(len(self.slots)))
        self.rng = Random(seed)
        self.baseline = set()
        self.active, self.owned, self.log = {}, {}, []
        self.attempt_started = {}
        self.last_start = {}
        self.closed = False
        self.unbound_first = False
        self.blocked, self.review = set(), []
        self.cooldown, self.route_failures = Counter(), Counter()
        self.global_counts, self.global_waves = Counter(), Counter()
        self.route_wave_t, self.global_wave_t = {}, {}
        self.final_inventory = None
        self.stop_reason = self.winner = None
        self.starts = self.next_start = 0

    @property
    def needs_review(self):
        return bool(self.review) or self.final_inventory in ("query_failed", "unexpected_sessions")

    def set_baseline(self, endpoints):
        self.baseline = set(endpoints)

    def is_expired(self, t):
        return t >= self.p["deadline_s"]

    def can_release(self, endpoint, attempt):
        return (endpoint not in self.baseline
                and self.owned.get(endpoint) == attempt
                and attempt != self.winner)

    def flag_review(self, attempt):
        if attempt not in self.review:
            self.review.append(attempt)

    def record_final_inventory(self, t, status, review_attempts=()):
        self.final_inventory = status
        if status in ("ok", "skipped"):
            return
        attempts = list(review_attempts)
        self.emit(t, "final_inventory_review", status=status, attempts=attempts)
        for attempt in attempts:
            self.flag_review(attempt)

    def emit(self, t, action, **data):
        self.log.append(dict(t=t, action=action, **data))

    def freeze(self, t, reason):
        if reason in ("user", "deadline"):
            self.closed = True
        if self.stop_reason is None:
            self.stop_reason = reason
            self.emit(t, "cancel_polling", reason=reason, drain=list(self.active))

    def dispatch(self, t):
        if self.is_expired(t):
            self.freeze(t, "deadline")
        if self.stop_reason:
            return
        if self.starts >= self.p["max_starts"]:
            if not self.active:
                self.freeze(t, "budget")
            return
        if self.blocked == set(self.slots):
            return self.freeze(t, "no_route")
        if t < self.next_start or len(self.active) >= self.p["parallel"]:
            return
        busy = set(self.active.values())
        for _ in range(len(self.queue)):
            slot = self.queue[0]
            self.queue.rotate(-1)
            route = self.slots[slot]
            if route in self.blocked or slot in busy or self.cooldown[route] > t:
                continue
            if route in self.last_start and t - self.last_start[route] < self.p["same_route_gap_s"]:
                continue
            self.starts += 1
            self.active[self.starts] = slot
            self.attempt_started[self.starts] = t
            self.last_start[route] = t
            self.next_start = t + self.p["start_gap_s"]
            self.emit(t, "start", attempt=self.starts, slot=slot, route=route)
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
            return None
        attempt = e["attempt"]
        if not positive(attempt) or attempt not in self.active:
            raise ValueError("Expected one terminal result per issued attempt")
        route = self.slots[self.active.pop(attempt)]
        started = self.attempt_started.pop(attempt)
        metrics = {key: e[key] for key in ("http_status", "request_s", "lookup_s")
                   if key in e}
        self.emit(t, "result", attempt=attempt, result=kind, **metrics)
        if kind == "ready":
            # The adapter must establish ownership independently of observed VRAM.
            endpoint = e.get("endpoint")
            if (not isinstance(endpoint, str) or not endpoint.strip() or endpoint in self.baseline
                    or e.get("owned") is not True):
                self.flag_review(attempt)
                self.unbound_first = self.winner is None and not self.closed
                self.freeze(t, "ownership_unknown")
                return "review"
            if endpoint in self.owned:
                self.emit(t, "duplicate_endpoint", attempt=attempt)
                return "duplicate_endpoint"
            if self.unbound_first and not self.closed:
                self.flag_review(attempt)  # Do not displace an unconfirmed first receipt.
                return "review"
            self.owned[endpoint] = attempt
            if self.winner is None and not self.closed:
                self.winner = attempt
                self.freeze(t, "winner")
                self.emit(t, "keep", attempt=attempt)
                return "keep"
            self.emit(t, "release_intent", attempt=attempt)
            return "release_intent"
        if kind == "uncertain":
            self.flag_review(attempt)
            self.freeze(t, "reconcile_required")
            return "review"
        if kind == "fatal":
            self.freeze(t, "fatal")
            return "fatal"
        if kind == "rejected":
            self.blocked.add(route)
            return "rejected"
        if kind in ("transient", "refused", "throttle"):
            same_wave = False
            if kind == "transient":
                same_wave = route in self.route_wave_t and started <= self.route_wave_t[route]
            elif not self.stop_reason:
                same_wave = kind in self.global_wave_t and started <= self.global_wave_t[kind]
                limit = kind + "_limit"
                self.global_counts[kind] += 1
                if self.global_counts[kind] >= self.p[limit]:
                    self.freeze(t, limit)
                elif not same_wave:
                    self.global_waves[kind] += 1
                    self.global_wave_t[kind] = t
            if self.stop_reason or self.starts >= self.p["max_starts"]:
                self.emit(t, "backoff_skipped", attempt=attempt, reason=self.stop_reason or "budget")
                return None
            self.backoff(t, attempt, route, kind, same_wave)
            return None
        raise ValueError("Unknown event")

    def backoff(self, t, attempt, route, kind, same_wave):
        if kind == "transient":
            if same_wave and self.cooldown[route] > t:
                self.emit(t, "backoff_skipped", attempt=attempt, reason="same_wave")
                return
            if not same_wave:
                self.route_failures[route] += 1
                self.route_wave_t[route] = t
            until = t + self.delay("route_wait_s", self.route_failures[route])
            self.cooldown[route] = max(self.cooldown[route], until)
            self.emit(t, "route_wait", route=route, until=self.cooldown[route])
        else:
            if same_wave and self.next_start > t:
                self.emit(t, "backoff_skipped", attempt=attempt, reason="same_wave")
                return
            pause = self.delay(kind + "_wait_s", self.global_waves[kind])
            self.next_start = max(self.next_start, t + pause)
            self.emit(t, "global_wait", until=self.next_start)


def summarize(state):
    """Read recorded times directly. Omit private job, session and inventory data."""
    attempts = {}
    for e in state["events"]:
        n = e.get("attempt")
        if e["action"] == "start":
            attempts[n] = dict(attempt=n, slot=e["slot"], route=e["route"], start_s=e["t"])
        elif e["action"] == "result":
            attempts[n].update(result=e["result"], result_s=e["t"], http_status=e.get("http_status"),
                               request_s=e.get("request_s"), lookup_s=e.get("lookup_s"))
        elif e["action"] == "backoff_skipped":
            attempts[n]["backoff_skipped"] = e["reason"]
    winner = state["winner"]
    if winner:
        winner = {k: winner[k] for k in ("slot", "route", "received_s", "verified_s")}
    first = next(iter(attempts.values()), {})
    baseline_count = state.get("baseline_count", len(state.get("baseline", ())))
    baseline_gpu_count = state.get("baseline_gpu_count")
    return dict(inventory_s=state["inventory_s"],
                baseline_count=baseline_count, baseline_gpu_count=baseline_gpu_count,
                first_start_s=first.get("start_s"), starts=state["starts"], winner=winner,
                stop=state["stop"], done=state["done"], pending=state["pending"],
                released=state["released"], review=state["review"],
                final_inventory=state.get("final_inventory"),
                finished_s=state["elapsed_s"] if state["done"] else None,
                attempts=list(attempts.values()))


def load_race(path, parser, seed=None, order=None):
    """Validate the same configuration before preview, replay or allocation."""
    try:
        config = json.loads(path.read_text())
        if order is not None:
            if not isinstance(config, dict) or not isinstance(config.get("policy"), dict):
                raise ValueError("routes and policy must be objects")
            config["policy"] = dict(config["policy"], order=parse_order_override(order))
        return Race(config, seed=seed)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(f"Invalid configuration: {exc}")


def replay(race, trace):
    race.set_baseline(trace.get("baseline", []))
    cursor = 0
    for t, events in groupby(trace["events"], key=lambda e: e["t"]):
        if type(t) is not int or t < cursor:
            raise ValueError("Events require nondecreasing whole seconds")
        for second in range(cursor, min(t, race.p["deadline_s"])):
            race.dispatch(second)
        if race.is_expired(t):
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
    ap.add_argument("--order", help="Comma-separated route names overriding policy.order")
    inputs = ap.add_mutually_exclusive_group()
    inputs.add_argument("--replay", type=Path, help="Synthetic JSON event trace")
    inputs.add_argument("--summary", type=Path, help="Read a recorded state.json without contacting Colab")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    if args.summary:
        try:
            state = json.loads(args.summary.read_text())
        except (OSError, ValueError) as exc:
            ap.error(f"Invalid run state: {exc}")
        if not isinstance(state, dict) or "done" not in state or "events" not in state:
            ap.error("Expected a live or completed state.json. Use --replay for synthetic events.")
        try:
            data = summarize(state)
        except KeyError as exc:
            ap.error(f"Missing field in run state: {exc}")
    else:
        race = load_race(args.config, ap, args.seed, args.order)
        if args.replay:
            try:
                trace = json.loads(args.replay.read_text())
                if "done" in trace:
                    ap.error("Use --summary for a recorded run")
                data = replay(race, trace)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                ap.error(f"Invalid trace for this policy: {exc}")
        else:
            data = {"slots": [{"slot": i, "route": name, **race.routes[name]}
                              for i, name in enumerate(race.slots)], "policy": race.p}
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
