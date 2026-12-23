"""Exercise the installed entry points against a private, offline CLI double."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SKILL = Path(__file__).resolve().parents[1] / "skills" / "colab-gpu"
ENTRY = SKILL / "scripts" / "acquire.py"

# Each CLI process gets its own local state file and sees the same server.
FAKE = r'''
from pathlib import Path
import json, os, sys, time
flag, config, verb, *args = sys.argv[1:]
assert flag == "--config" and os.environ["COLAB_CLI_ASSIGN_RETRIES"] == "0"
config = Path(config)
root = config.parent
mode = os.environ["TEST_MODE"]
with (root / "calls").open("a") as stream:
    stream.write(json.dumps([verb, *args]) + "\n")
if verb == "sessions":
    if mode == "stderr-warning":
        print("Warning: Keyring 'login' is locked; waiting on unlock prompt.", file=sys.stderr)
    if mode == "bad-inventory":
        print("unexpected format")
        sys.exit(0)
    is_final_inventory = config.name == "inventory.json" and (root / "inv-seen").exists()
    if config.name == "inventory.json":
        (root / "inv-seen").touch()
    if is_final_inventory and mode == "final-query-fail":
        print("Temporary backend error", file=sys.stderr)
        sys.exit(1)
    print("[colab] Notice: test")
    if config.exists():
        if mode == "cancel-during-lookup":
            (root / "cancel").touch()
        name, endpoint = config.read_text().split()
    else:
        name, endpoint = "?", ""
    active = ["old", *(p.name[3:] for p in root.glob("vm-*"))]
    if is_final_inventory and mode == "race-reappear" and "ep1" not in active:
        active.append("ep1")
    if is_final_inventory and mode == "final-foreign-session":
        active.append("foreign")
    for ep in active:
        label = name if endpoint == ep else "?"
        print(f"[{label}] {ep} | Hardware: A100 | Shape: Standard | Variant: GPU")
elif verb == "new":
    assert args[0] == "-s" and args[2] == "--gpu"
    session = args[1]
    n = int(session.split("-")[-1])
    if mode == "auth-eof":
        print("To authorize colab-cli, visit this URL in any browser:", file=sys.stderr)
        print("EOFError: EOF when reading a line PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode in ("refused", "transient", "throttle"):
        print({"refused": "[colab] Allocation refused (precondition failed).",
               "transient": "[colab] Backend returned HTTP 503 while allocating L4.",
               "throttle": "Failed to issue request: Too Many Requests"}[mode],
              "PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "rejected":
        print("[colab] Backend rejected accelerator 'A100'.", file=sys.stderr)
        sys.exit(1)
    if mode in ("race-with-refused", "race-with-transient"):
        if n == 1:
            # Attempt 1 creates the VM on the server, then sleeps so attempt 2's
            # 412/503 arrives while ep1 exists on the server but is not yet in r.owned.
            (root / "vm-ep1").touch()
            config.write_text(f"{session} ep1")
            end = time.monotonic() + 5
            while not (root / "sibling-done").exists() and time.monotonic() < end:
                time.sleep(0.02)
            time.sleep(0.15)
            print("[colab] Session READY.")
            sys.exit(0)
        end = time.monotonic() + 5
        while not (root / "vm-ep1").exists() and time.monotonic() < end:
            time.sleep(0.02)
        (root / "sibling-done").touch()
        if mode == "race-with-refused":
            print("[colab] Allocation refused (precondition failed).", file=sys.stderr)
        else:
            print("[colab] Backend returned HTTP 503 while allocating A100.", file=sys.stderr)
        sys.exit(1)
    if mode == "cancel":
        end = time.monotonic() + 5
        while not (root / "cancel").exists() and time.monotonic() < end:
            time.sleep(0.03)
        assert (root / "cancel").exists()
    if mode in ("race", "race-reappear", "leak") and n == 1:
        end = time.monotonic() + 8
        while not (root / "vm-ep2").exists() and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.4)
    if mode == "six":
        (root / f"parent-{n}").write_text(str(os.getppid()))
    if mode == "six" and n < 6:
        end = time.monotonic() + 15
        while not (root / "vm-ep6").exists() and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.5)
    ep = "old" if mode == "baseline" else f"ep{n}"
    if ep != "old":
        (root / f"vm-{ep}").touch()
    if mode == "refused-orphan":
        print("[colab] Allocation refused (precondition failed).", file=sys.stderr)
        sys.exit(1)
    if mode != "orphan":
        config.write_text(f"{session} {ep}")
    if mode in ("orphan", "lost-reply", "cancel-during-lookup"):
        print("ReadTimeout: PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    print("[colab] Session READY.")
elif verb == "stop":
    assert args[0] == "-s" and args[1] != "old"
    if mode != "leak":
        (root / f"vm-{args[1]}").unlink()
else:
    sys.exit(1)
'''


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "run"
        fake = self.root / "colab"
        fake.write_text("#!" + sys.executable + "\n" + FAKE)
        fake.chmod(0o700)
        self.cfg = json.loads((SKILL / "config.json").read_text())
        self.cfg["policy"].update(start_gap_s=1, deadline_s=12)
        self.path = self.root / "policy.json"

    def command(self, action, *args):
        return [sys.executable, "-B", str(ENTRY), action, "--run-dir", str(self.directory), *args]

    def environment(self, mode):
        # Never fall back to an installed Colab CLI, even if the fake is missing.
        return dict(os.environ, PATH=str(self.root), TEST_MODE=mode)

    def invoke(self, mode, code=0, extra=()):
        self.path.write_text(json.dumps(self.cfg))
        proc = subprocess.run(self.command("start", "--config", str(self.path), *extra),
                              env=self.environment(mode), capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        self.assertNotIn("PRIVATE_TEST_OUTPUT", proc.stdout + proc.stderr)
        return json.loads(proc.stdout.splitlines()[-1])

    def calls(self, verb):
        calls = (self.directory / "calls").read_text().splitlines()
        return [c for c in map(json.loads, calls) if c[0] == verb]

    def test_single_high_memory_slot(self):
        self.cfg["policy"]["order"] = ["a100-hm"]
        winner = self.invoke("success")["winner"]
        self.assertEqual((winner["slot"], winner["route"]), (0, "a100-hm"))
        self.assertTrue(Path(winner["config"]).exists())
        self.assertEqual(self.calls("new"), [["new", "-s", winner["session"],
                                              "--gpu", "A100", "--high-mem"]])
        self.assertEqual(self.calls("stop"), [])

    def test_order_flag_overrides_policy_for_preview_and_start(self):
        proc = subprocess.run([sys.executable, "-B", str(ENTRY.with_name("poll.py")),
                               "--order", "t4,l4"], env=self.environment("success"),
                              check=True, capture_output=True, text=True, timeout=3)
        preview = json.loads(proc.stdout)
        self.assertEqual([(s["slot"], s["route"], s["gpu"]) for s in preview["slots"]],
                         [(0, "t4", "T4"), (1, "l4", "L4")])
        self.assertFalse(self.directory.exists())
        winner = self.invoke("success", extra=("--order", "t4"))["winner"]
        self.assertEqual((winner["slot"], winner["route"]), (0, "t4"))
        self.assertEqual(self.calls("new"), [["new", "-s", winner["session"], "--gpu", "T4"]])

    def test_preview_resolves_custom_slots_without_running_colab(self):
        self.cfg["policy"].update(order=["l4", "a100-std", "l4"], parallel=2)
        self.path.write_text(json.dumps(self.cfg))
        proc = subprocess.run([sys.executable, "-B", str(ENTRY.with_name("poll.py")),
                               "--config", str(self.path)], env=self.environment("success"),
                              check=True, capture_output=True, text=True, timeout=3)
        preview = json.loads(proc.stdout)
        self.assertEqual(preview["policy"]["parallel"], 2)
        self.assertEqual([(s["slot"], s["route"], s["gpu"]) for s in preview["slots"]],
                         [(0, "l4", "L4"), (1, "a100-std", "A100"), (2, "l4", "L4")])
        self.assertFalse(self.directory.exists())

    def test_invalid_order_fails_before_inventory(self):
        self.cfg["policy"]["order"] = [0, 2, 4, 3, 1, 5]
        self.path.write_text(json.dumps(self.cfg))
        proc = subprocess.run(self.command("start", "--config", str(self.path)),
                              env=self.environment("success"), capture_output=True, text=True, timeout=3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("policy.order", proc.stderr)
        self.assertFalse(self.directory.exists())

    def test_config_errors_are_consistent_before_any_request(self):
        poll = [sys.executable, "-B", str(ENTRY.with_name("poll.py"))]
        commands = [self.command("start"), poll, [*poll, "--replay", str(SKILL / "example.json")]]
        self.cfg["policy"]["order"] = ["missing"]
        for content in ("{", json.dumps(self.cfg)):
            self.path.write_text(content)
            for cmd in commands:
                with self.subTest(command=cmd, config=content):
                    proc = subprocess.run([*cmd, "--config", str(self.path)], env=self.environment("success"),
                                          capture_output=True, text=True, timeout=3)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn("Invalid configuration", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertFalse(self.directory.exists())

    def test_summary_reports_corrupt_state_without_traceback(self):
        bad = self.root / "bad-state.json"
        bad.write_text("{")
        proc = subprocess.run([sys.executable, "-B", str(ENTRY.with_name("poll.py")),
                               "--summary", str(bad)], env=self.environment("success"),
                              capture_output=True, text=True, timeout=3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Invalid run state", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_cancel_missing_directory_reports_error_without_traceback(self):
        proc = subprocess.run(self.command("cancel"), env=self.environment("success"),
                              capture_output=True, text=True, timeout=3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Run directory does not exist", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_replay_reports_a_trace_that_does_not_match_the_policy(self):
        self.cfg["policy"].update(order=["l4", "a100-std"], parallel=2)
        self.path.write_text(json.dumps(self.cfg))
        proc = subprocess.run([sys.executable, "-B", str(ENTRY.with_name("poll.py")),
                               "--config", str(self.path), "--replay", str(SKILL / "example.json")],
                              env=self.environment("success"), capture_output=True, text=True, timeout=3)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("trace", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def summary(self):
        state = self.directory / "state.json"
        original = state.read_bytes()
        proc = subprocess.run([sys.executable, "-B", str(ENTRY.with_name("poll.py")),
                               "--summary", str(state)], env=self.environment("success"),
                              check=True, capture_output=True, text=True, timeout=3)
        self.assertEqual(original, state.read_bytes())
        self.assertNotIn("PRIVATE_TEST_OUTPUT", original.decode() + proc.stdout)
        return json.loads(proc.stdout)

    def test_summary_exposes_only_diagnostics(self):
        self.cfg["policy"]["max_starts"] = 1
        self.invoke("transient", 1)
        summary = self.summary()
        self.assertEqual(summary["attempts"][0]["slot"], 0)
        self.assertEqual(summary["starts"], 1)
        attempt, = summary["attempts"]
        self.assertEqual((attempt["http_status"], attempt["result"]), (503, "transient"))
        self.assertGreaterEqual(attempt["request_s"], 0)
        self.assertIsNone(attempt["lookup_s"])
        self.assertLessEqual(summary["inventory_s"], summary["first_start_s"])
        self.assertEqual(len(self.calls("new")), 1)
        # Initial inventory + one final inventory check after drain; no per-503 lookup.
        self.assertEqual(len(self.calls("sessions")), 2)

    def test_stderr_warnings_do_not_break_inventory(self):
        self.cfg["policy"]["order"] = ["l4"]
        report = self.invoke("stderr-warning", 0)
        self.assertEqual(report["winner"]["endpoint"], "ep1")
        self.assertEqual(report["review"], [])

    def test_missing_oauth_eof_is_fatal_not_review(self):
        self.cfg["policy"]["order"] = ["l4"]
        report = self.invoke("auth-eof", 1)
        self.assertEqual(report["stop"], "fatal")
        self.assertEqual(report["review"], [])
        self.assertEqual(report["final_inventory"], "skipped")
        self.assertIsNone(report["winner"])

    def test_reappearing_released_endpoint_flagged_at_final_check(self):
        report = self.invoke("race-reappear", 2)
        self.assertEqual(report["winner"]["endpoint"], "ep2")
        self.assertEqual(report["released"], [])
        self.assertEqual(report["review"], [1])
        self.assertEqual(report["final_inventory"], "unexpected_sessions")
        # Never stop a reappearing endpoint a second time based on historical ownership.
        self.assertEqual(self.calls("stop"), [["stop", "-s", "ep1"]])
        summary = self.summary()
        self.assertEqual(summary["final_inventory"], "unexpected_sessions")
        self.assertEqual(summary["review"], [1])
        self.assertEqual(summary["released"], [])
        self.assertNotIn("ep1", json.dumps(summary))

    def test_final_inventory_exceptions_reported_in_report_and_summary(self):
        for mode, expected in (("final-query-fail", "query_failed"),
                               ("final-foreign-session", "unexpected_sessions")):
            with self.subTest(mode=mode):
                self.directory = self.root / mode
                self.cfg["policy"]["order"] = ["l4"]
                report = self.invoke(mode, 2)
                self.assertEqual(report["winner"]["endpoint"], "ep1")
                self.assertEqual(report["stop"], "winner")
                self.assertEqual(report["review"], [])
                self.assertEqual(report["final_inventory"], expected)
                self.assertEqual(self.calls("stop"), [])
                summary = self.summary()
                self.assertEqual(summary["final_inventory"], expected)
                self.assertEqual(summary["review"], [])
                self.assertNotIn("foreign", json.dumps(summary))

    def test_concurrent_win_with_sibling_refused_or_transient_exits_cleanly(self):
        for mode in ("race-with-refused", "race-with-transient"):
            with self.subTest(mode=mode):
                self.directory = self.root / mode
                self.cfg["policy"].update(order=["l4", "a100-std"], parallel=2)
                report = self.invoke(mode, 0)
                self.assertEqual(report["winner"]["endpoint"], "ep1")
                self.assertEqual(report["review"], [])
                self.assertEqual(report["stop"], "winner")
                self.assertEqual(self.calls("stop"), [])

    def test_refusal_and_throttle_keep_http_status(self):
        policy = self.cfg["policy"]
        for mode, status, result in (("refused", 412, "refused"),
                                     ("throttle", 429, "throttle")):
            with self.subTest(mode=mode):
                self.directory = self.root / mode
                limit = result + "_limit"
                self.cfg["policy"] = {**policy, limit: 1}
                self.assertEqual(self.invoke(mode, 1)["stop"], limit)
                row, = self.summary()["attempts"]
                self.assertEqual((row["http_status"], row["result"]), (status, result))
                self.assertEqual(row["backoff_skipped"], limit)

    def test_first_reply_wins_late_session_released(self):
        report = self.invoke("race")
        self.assertEqual(report["winner"]["endpoint"], "ep2")
        self.assertEqual((report["starts"], report["released"]), (2, [1]))
        self.assertEqual(report["final_inventory"], "ok")
        self.assertEqual(self.calls("stop"), [["stop", "-s", "ep1"]])
        self.assertTrue((self.directory / "vm-ep2").exists())
        summary = self.summary()
        self.assertEqual(summary["final_inventory"], "ok")
        self.assertNotIn("ep2", json.dumps(summary))
        self.assertNotIn(str(self.directory), json.dumps(summary))
        self.assertLessEqual(summary["winner"]["received_s"], summary["winner"]["verified_s"])
        self.assertLess(summary["winner"]["verified_s"], summary["finished_s"])
        self.assertEqual(summary["released"], [1])

    def test_one_coordinator_owns_six_concurrent_cli_processes(self):
        self.cfg["policy"].update(order=["g4", "a100-hm", "l4", "a100-std", "g4", "l4"],
                                  parallel=6, same_route_gap_s=1, deadline_s=24)
        self.path.write_text(json.dumps(self.cfg))
        with subprocess.Popen(self.command("start", "--config", str(self.path)),
                              env=self.environment("six"), stdout=subprocess.PIPE, text=True) as coordinator:
            out, _ = coordinator.communicate(timeout=30)
        for n in range(1, 7):
            self.assertEqual((self.directory / f"parent-{n}").read_text(), str(coordinator.pid))
        handoff, report = map(json.loads, out.splitlines())
        self.assertFalse(handoff["done"])
        self.assertEqual(handoff["winner"], report["winner"])
        self.assertEqual(len(handoff["pending"]), 5)
        self.assertTrue(report["done"])
        state = json.loads((self.directory / "state.json").read_text())
        self.assertNotIn("mode", report)
        self.assertNotIn("workers", state)
        self.assertNotIn("worker", report["winner"])
        self.assertFalse(list(self.directory.glob("request-*")))
        self.assertFalse((self.directory / "stop").exists())
        self.assertEqual(coordinator.returncode, 0, out)
        self.assertEqual(report["winner"]["endpoint"], "ep6")
        self.assertEqual(sorted(report["released"]), [1, 2, 3, 4, 5])
        self.assertEqual([c[4] for c in self.calls("new")], ["G4", "A100", "L4", "A100", "G4", "L4"])
        self.assertEqual([p.name for p in self.directory.glob("vm-*")], ["vm-ep6"])

    def test_unverified_release_is_reported(self):
        self.cfg["policy"].update(order=["l4", "a100-std", "l4"], parallel=2)
        report = self.invoke("leak", 2)
        self.assertEqual(report["review"], [1])
        self.assertEqual(report["released"], [])
        self.assertEqual(report["winner"]["endpoint"], "ep2")
        jobs = json.loads((self.directory / "state.json").read_text())["jobs"]
        self.assertEqual(jobs[str(report["review"][0])]["slot"], 0)
        self.assertEqual(report["winner"]["slot"], 1)

    def test_unknown_allocation_preserved(self):
        report = self.invoke("orphan", 2)
        self.assertEqual(report["review"], [1])
        self.assertEqual(self.calls("stop"), [])
        self.assertNotIn("PRIVATE_TEST_OUTPUT", (self.directory / "state.json").read_text())

    def test_baseline_protected(self):
        report = self.invoke("baseline", 2)
        self.assertIsNone(report["winner"])
        self.assertFalse(self.calls("stop"))

    def test_removed_entry_points_fail_before_allocating(self):
        for cmd in (self.command("worker", "--id", "0"), self.command("start", "--local")):
            with self.subTest(cmd=cmd):
                proc = subprocess.run(cmd, env=self.environment("success"), capture_output=True, timeout=3)
                self.assertEqual(proc.returncode, 2)
                self.assertFalse(self.directory.exists())

    def test_cancel_inflight(self):
        env = self.environment("cancel")
        with subprocess.Popen(self.command("start"), env=env,
                              stdout=subprocess.PIPE, text=True) as coordinator:
            end = time.monotonic() + 4
            while time.monotonic() < end:
                if (self.directory / "calls").exists() and self.calls("new"):
                    break
                time.sleep(0.03)
            subprocess.run(self.command("cancel"), env=env, check=True, timeout=3)
            out, _ = coordinator.communicate(timeout=6)
        self.assertEqual(coordinator.returncode, 1)
        report = json.loads(out.splitlines()[-1])
        self.assertEqual((report["stop"], report["starts"]), ("user", 1))
        self.assertIsNone(report["winner"])
        self.assertEqual(report["released"], [1])

    def test_obtain_binding_after_lost_reply(self):
        report = self.invoke("lost-reply")
        self.assertEqual(report["winner"]["endpoint"], "ep1")
        self.assertEqual(report["starts"], 1)

    def test_cancellation_during_reconciliation(self):
        report = self.invoke("cancel-during-lookup", 1)
        self.assertIsNone(report["winner"])
        self.assertEqual(report["released"], [1])

    def test_refusal_with_unknown_endpoint_stops_for_review(self):
        self.cfg["policy"]["max_starts"] = 1
        report = self.invoke("refused-orphan", 2)
        self.assertEqual(report["review"], [1])
        self.assertFalse(self.calls("stop"))

    def test_invalid_inventory_never_allocates(self):
        self.assertEqual(self.invoke("bad-inventory", 1)["stop"], "inventory_failed")
        self.assertFalse(self.calls("new"))

    def test_disabled_shape_exits(self):
        self.cfg["routes"] = {"a100-hm": self.cfg["routes"]["a100-hm"]}
        self.cfg["policy"]["order"] = ["a100-hm"]
        self.assertEqual(self.invoke("rejected", 1)["stop"], "no_route")
        self.assertEqual(len(self.calls("new")), 1)

    def test_colab_cli_env_override_and_missing_binary_validation(self):
        alt = self.root / "venv-bin" / "custom-colab"
        alt.parent.mkdir()
        alt.write_text((self.root / "colab").read_text())
        alt.chmod(0o700)
        self.cfg["policy"]["order"] = ["l4"]
        self.path.write_text(json.dumps(self.cfg))

        # Works when PATH is empty and COLAB_CLI points to a custom venv binary.
        env = dict(os.environ, PATH="", COLAB_CLI=str(alt), TEST_MODE="success")
        proc = subprocess.run(self.command("start", "--config", str(self.path)),
                              env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertEqual(json.loads(proc.stdout.splitlines()[-1])["winner"]["endpoint"], "ep1")

        # Missing or empty COLAB_CLI fails before creating run dir and omits private path.
        for label, extra_env in (
            ("missing-path", {"PATH": ""}),
            ("empty-env", {"PATH": "", "COLAB_CLI": "   "}),
            ("missing-env", {"PATH": "", "COLAB_CLI": "/private/secret/no-such-colab"}),
        ):
            with self.subTest(label=label):
                self.directory = self.root / f"run-{label}"
                bad_env = {k: v for k, v in os.environ.items() if k != "COLAB_CLI"}
                bad_env.update(extra_env, TEST_MODE="success")
                bad = subprocess.run(self.command("start", "--config", str(self.path)),
                                     env=bad_env, capture_output=True, text=True, timeout=5)
                self.assertEqual(bad.returncode, 2, (bad.stdout, bad.stderr))
                self.assertIn("COLAB_CLI", bad.stderr)
                self.assertNotIn("/private/secret/no-such-colab", bad.stderr)
                self.assertNotIn("Traceback", bad.stderr)
                self.assertFalse(self.directory.exists())

    def test_baseline_counts_and_redacted_stderr_progress_preserve_stdout_contract(self):
        self.cfg["policy"].update(order=["l4"], max_starts=1)
        self.path.write_text(json.dumps(self.cfg))
        proc = subprocess.run(self.command("start", "--config", str(self.path)),
                              env=self.environment("transient"), capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
        self.assertNotIn("PRIVATE_TEST_OUTPUT", proc.stdout + proc.stderr)
        self.assertNotIn("old", proc.stderr)
        self.assertNotIn(str(self.directory), proc.stderr)
        # Stdout remains a single final JSON report line.
        stdout_lines = proc.stdout.splitlines()
        self.assertEqual(len(stdout_lines), 1)
        report = json.loads(stdout_lines[0])
        self.assertEqual(report["baseline_count"], 1)
        self.assertEqual(report["baseline_gpu_count"], 1)
        # Stderr includes redacted baseline notice and per-attempt progress line.
        self.assertIn("[colab-gpu] baseline_sessions=1 baseline_gpu=1", proc.stderr)
        self.assertRegex(proc.stderr, r"\[colab-gpu\] attempt=1 route=l4 result=transient http=503 request_s=")
        # Summary exposes redacted baseline counts.
        summary = self.summary()
        self.assertEqual(summary["baseline_count"], 1)
        self.assertEqual(summary["baseline_gpu_count"], 1)
        self.assertNotIn("old", json.dumps(summary))
