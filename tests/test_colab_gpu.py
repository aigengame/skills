import asyncio
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(HERE / "colab-gpu" / "scripts"))
try:
    import acquire
    from poll import DEFAULT, Race, replay, summarize
finally:
    sys.path.pop(0)


def event(t, n, result, **attrs):
    return dict(t=t, attempt=n, result=result, **attrs)


def ready(t, n, endpoint, **attrs):
    return event(t, n, "ready", owned=True, endpoint=endpoint, **attrs)


def actions(result, name):
    return [e for e in result["actions"] if e["action"] == name]


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(DEFAULT.read_text())

    def run_trace(self, *events, **args):
        return replay(Race(self.cfg, seed=0), dict(events=events, **args))

    def test_default_slots_and_stagger(self):
        result = self.run_trace(end_s=45)
        self.assertEqual([(e["slot"], e["route"], e["t"]) for e in actions(result, "start")],
                         [(0, "g4", 0), (1, "a100-hm", 2), (2, "l4", 4),
                          (3, "a100-std", 6), (4, "g4", 8), (5, "l4", 10)])
        self.assertEqual(len(result["pending"]), 6)

    def test_repeated_routes_have_independent_slots_and_shared_spacing(self):
        self.cfg["policy"]["order"] = ["l4", "l4"]
        result = self.run_trace(event(9, 1, "transient", reconciled=True), end_s=60)
        starts = actions(result, "start")
        self.assertEqual([e["slot"] for e in starts], [0, 1, 0])
        self.assertEqual([e["t"] for e in starts[:2]], [0, 6])
        self.assertGreaterEqual(starts[2]["t"], actions(result, "route_wait")[0]["until"])

    def test_rejected_route_disables_all_its_slots(self):
        self.cfg["policy"]["order"] = ["g4", "g4", "l4"]
        result = self.run_trace(event(1, 1, "rejected"), event(3, 2, "rejected"))
        self.assertEqual(result["stop"], "no_route")
        self.assertEqual([e["route"] for e in actions(result, "start")], ["g4", "l4"])

    def test_inflight_cap(self):
        self.cfg["policy"]["parallel"] = 2
        self.assertEqual(self.run_trace(end_s=100)["starts"], 2)
        result = self.run_trace(event(5, 1, "transient", reconciled=True), end_s=100)
        self.assertEqual(result["pending"], [2, 3])
        self.assertEqual([e["route"] for e in actions(result, "start")], ["g4", "a100-hm", "l4"])

    def test_zero_probe_and_smaller_vram_both_win(self):
        for extra in ({}, {"vram_mib": 40960}, {"vram_mib": 0}):
            result = self.run_trace(ready(3, 2, "A", **extra), ready(4, 1, "B", vram_mib=98000),
                                    end_s=100)
            self.assertEqual(result["winner"], 2)
            self.assertEqual(result["starts"], 2)
            self.assertEqual([x["attempt"] for x in actions(result, "release_intent")], [1])

    def test_same_second_and_late_success(self):
        trace = json.loads((HERE / "colab-gpu" / "example.json").read_text())
        result = replay(Race(self.cfg, seed=0), trace)
        self.assertEqual(result["winner"], 2)
        self.assertEqual(len(actions(result, "keep")), 1)
        self.assertEqual([x["attempt"] for x in actions(result, "release_intent")], [3, 4])
        self.assertFalse(result["pending"])
        self.assertEqual(result["starts"], 4)

    def test_protected_endpoints(self):
        r = self.run_trace(ready(7, 1, "A"), ready(7, 2, "A"), ready(8, 3, "old"),
                           event(10, 4, "ready", endpoint="unknown"), baseline=["old"])
        self.assertEqual(r["winner"], 1)
        self.assertEqual(r["review"], [3, 4])
        self.assertFalse(actions(r, "release_intent"))

    def test_late_arrival_after_cancel_or_deadline(self):
        for t, trace in [(5, [{"t": 3, "result": "cancel"}]), (600, [])]:
            r = self.run_trace(*trace, ready(t, 1, "X"))
            self.assertIsNone(r["winner"])
            self.assertEqual(len(actions(r, "release_intent")), 1)

    def test_throttle_honors_long_retry_after(self):
        r = self.run_trace(event(1, 1, "throttle", retry_after_s=250), end_s=251)
        self.assertEqual([a["t"] for a in actions(r, "start")], [0, 251])

    def test_default_response_limits_across_routes(self):
        for kind, limit in (("refused", 6), ("throttle", 3)):
            with self.subTest(kind=kind):
                replies = [event(2 * limit, n, kind) for n in range(1, limit + 1)]
                r = self.run_trace(*replies, end_s=500)
                self.assertEqual(r["stop"], kind + "_limit")
                self.assertEqual(r["starts"], limit)
                self.assertEqual(len(actions(r, "global_wait")), limit - 1)

    def test_mixed_responses_count_separately_across_retries(self):
        self.cfg["policy"].update(refused_limit=3, throttle_limit=2,
                                  refused_wait_s=[1, 1, 1], throttle_wait_s=[1, 1, 1])
        for last in ("refused", "throttle"):
            with self.subTest(last=last):
                r = self.run_trace(event(6, 1, "refused"), event(6, 2, "throttle"),
                                   event(6, 3, "refused"), event(8, 4, last))
                self.assertEqual([a["t"] for a in actions(r, "start")], [0, 2, 4, 7])
                self.assertEqual(r["stop"], last + "_limit")

    def test_drain_accounts_for_late_errors_without_retrying(self):
        r = self.run_trace(ready(9, 3, "L"), event(10, 4, "refused"),
                           event(11, 1, "transient", reconciled=True),
                           event(12, 2, "throttle"), event(13, 5, "uncertain"))
        self.assertFalse(actions(r, "global_wait") or actions(r, "route_wait"))
        self.assertEqual([e["attempt"] for e in actions(r, "backoff_skipped")], [4, 1, 2])
        self.assertEqual(r["review"], [5])
        self.assertEqual(r["winner"], 3)
        self.assertFalse(r["pending"])

    def test_summary_of_recorded_fractional_times_does_not_reschedule(self):
        record = dict(starts=1, inventory_s=1.701,
                      winner=dict(route="l4", slot=2, received_s=27.961, verified_s=28.303,
                                  session="PRIVATE", config="PRIVATE", endpoint="PRIVATE"),
                      done=True, stop="winner", elapsed_s=51.429, pending=[], released=[], review=[],
                      events=[dict(t=24.287, action="start", attempt=1, route="l4", slot=2),
                              dict(t=27.961, action="result", attempt=1, result="ready"),
                              dict(t=27.961, action="keep", attempt=1)])
        report = summarize(record)
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertEqual(report["first_start_s"], 24.287)
        self.assertEqual(report["winner"]["received_s"], 27.961)
        self.assertEqual(report["winner"]["verified_s"], 28.303)
        self.assertEqual(report["finished_s"], 51.429)
        self.assertEqual(report["attempts"][0]["result_s"], 27.961)
        self.assertIsNone(report["attempts"][0]["http_status"])

    def test_transient_shared_wait(self):
        r = self.run_trace(event(1, 1, "transient", reconciled=True), end_s=22)
        delay = actions(r, "route_wait")[0]["until"]
        self.assertTrue(11 <= delay <= 21)
        starts = actions(r, "start")
        self.assertEqual(starts[1]["t"], 2)
        self.assertGreaterEqual([a for a in starts if a["route"] == "g4"][1]["t"], delay)

    def test_uncertain_blocks_new_attempts(self):
        for outcome in ("uncertain", "transient"):
            r = self.run_trace(event(1, 1, outcome), end_s=500)
            self.assertEqual((r["starts"], r["review"]), (1, [1]))

    def test_shape_rejected_not_whole_family(self):
        r = self.run_trace(event(3, 2, "rejected"), end_s=100)
        self.assertIn("a100-std", [a["route"] for a in actions(r, "start")])

    def test_fatal(self):
        r = self.run_trace(event(1, 1, "fatal"), end_s=100)
        self.assertEqual((r["starts"], r["stop"]), (1, "fatal"))

    def test_start_budget(self):
        self.cfg["policy"]["max_starts"] = 1
        r = self.run_trace(event(1, 1, "transient", reconciled=True), end_s=100)
        self.assertEqual((r["starts"], r["stop"]), (1, "budget"))

    def test_order_requires_known_route_names(self):
        for order in ([], [0, 2], ["missing"], ["g4", False], "l4"):
            self.cfg["policy"]["order"] = order
            with self.subTest(order=order), self.assertRaises(ValueError):
                Race(self.cfg)

    def test_response_limits_are_required_positive_integers(self):
        for key in ("refused_limit", "throttle_limit"):
            policy = self.cfg["policy"].copy()
            del policy[key]
            with self.subTest(key=key), self.assertRaisesRegex(KeyError, key):
                Race({**self.cfg, "policy": policy})
            for value in (0, True, 1.5):
                policy[key] = value
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    Race({**self.cfg, "policy": policy})

    def test_routes_accept_only_gpu_and_high_mem(self):
        self.cfg["routes"]["l4"]["workers"] = [0]
        with self.assertRaises(ValueError):
            Race(self.cfg)

    def test_duplicate_shapes_cannot_bypass_cooldown(self):
        self.cfg["routes"]["other"] = dict(self.cfg["routes"]["g4"])
        with self.assertRaises(ValueError):
            Race(self.cfg)

    def test_l4_has_one_effective_shape(self):
        self.cfg["routes"]["l4-hm"] = dict(gpu="L4", high_mem=True)
        self.cfg["policy"]["order"] = ["l4", "l4-hm"]
        with self.assertRaisesRegex(ValueError, "Duplicate request shape"):
            Race(self.cfg)

    def test_late_failure_never_shortens_cooldown(self):
        trace = dict(events=[event(t, n, "transient", reconciled=True)
                             for t, n in [(11, 1), (12, 5), (60, 7), (61, 8)]], end_s=140)
        r = replay(Race(self.cfg, seed=3), trace)
        waits = [a["until"] for a in actions(r, "route_wait")]
        self.assertEqual(waits, sorted(waits))
        self.assertGreaterEqual(actions(r, "start")[8]["t"], waits[-1])

    def test_boolean_is_not_an_attempt(self):
        with self.assertRaises(ValueError):
            self.run_trace(ready(6, True, "E"))

    def test_first_unbound_receipt_freezes_for_review(self):
        r = self.run_trace(event(3, 1, "ready", owned=False), ready(4, 2, "B"), end_s=10)
        self.assertEqual((r["starts"], r["winner"], r["review"]), (2, None, [1, 2]))
        self.assertFalse(actions(r, "release_intent"))

    def test_six_inflight_before_first_success(self):
        r = self.run_trace(ready(11, 6, "L", vram_mib=1), end_s=20)
        self.assertEqual((r["starts"], r["winner"], r["pending"]), (6, 6, [1, 2, 3, 4, 5]))


class ReceiptOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_during_recovery_wins_even_if_lookup_crosses_deadline(self):
        for recovery in (1.21, 2.11):
            with self.subTest(recovery=recovery), tempfile.TemporaryDirectory() as tmp:
                cfg = json.loads(DEFAULT.read_text())
                cfg["policy"].update(start_gap_s=1, deadline_s=2)
                coordinator = acquire.Coordinator(Path(tmp) / "run", Race(cfg))
                now = 0
                coordinator.elapsed = lambda: now
                second_started = asyncio.Event()
                lookup = asyncio.Event()
                replied = asyncio.Event()

                async def request(path, *args, timeout):
                    nonlocal now
                    self.assertEqual(args[0], "new")
                    if Path(path).name == "cli-1.json":
                        now = 1
                        await second_started.wait()
                        return None, ""
                    second_started.set()
                    await lookup.wait()
                    now = 1.06
                    replied.set()
                    return 0, "[colab] Session READY."

                async def sessions(path):
                    nonlocal now
                    if Path(path).name == "inventory.json":
                        return {}
                    if Path(path).name == "cli-1.json":
                        lookup.set()
                        await replied.wait()
                        now = recovery
                        return {"first": coordinator.jobs[1]["session"]}
                    return {"second": coordinator.jobs[2]["session"]}

                with (patch.object(acquire, "cli", request), patch.object(acquire, "sessions", sessions),
                      patch.object(coordinator, "release", return_value=True) as release,
                      redirect_stdout(io.StringIO()) as output):
                    code = await asyncio.wait_for(coordinator.run(), 3)
                self.assertEqual(code, 0)
                handoff, final = map(json.loads, output.getvalue().splitlines())
                self.assertEqual(handoff["winner"]["endpoint"], "second")
                self.assertEqual(handoff["winner"]["received_s"], 1.06)
                self.assertEqual(handoff["winner"]["verified_s"], recovery)
                self.assertEqual(handoff["pending"], [1])
                self.assertEqual(coordinator.jobs[1]["received_s"], recovery)
                self.assertEqual(final["released"], [1])
                self.assertEqual(final["starts"], 2)
                release.assert_awaited_once_with(1)


if __name__ == "__main__":
    unittest.main()
