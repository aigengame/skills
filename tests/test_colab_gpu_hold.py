"""Unit and offline CLI-double tests for skills/colab-gpu/scripts/hold.py."""
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

SKILL = Path(__file__).resolve().parents[1] / "skills" / "colab-gpu"
SCRIPTS = SKILL / "scripts"
ENTRY = SCRIPTS / "hold.py"

sys.path.insert(0, str(SCRIPTS))
try:
    import hold
finally:
    sys.path.pop(0)


FAKE = r'''
from pathlib import Path
import json, os, signal, subprocess, sys, time
flag, config, verb, *args = sys.argv[1:]
assert flag == "--config"
config = Path(config)
root = Path(os.environ["FAKE_ROOT"])
mode = os.environ["TEST_MODE"]
with (root / "calls").open("a") as stream:
    stream.write(json.dumps([verb, *args]) + "\n")

if verb == "sessions":
    sess_count_file = root / "sessions-count"
    sn = int(sess_count_file.read_text()) + 1 if sess_count_file.exists() else 1
    sess_count_file.write_text(str(sn))
    if mode == "pause-expiry-sessions" and sn == 2:
        (root / "expiry-sessions-paused").touch()
        end = time.monotonic() + 10
        while not (root / "resume-expiry-sessions").exists() and time.monotonic() < end:
            time.sleep(0.02)
    if mode == "slow-failure-sessions" and sn == 2:
        time.sleep(3)
    if mode == "stderr-warning":
        print("Warning: Keyring 'login' is locked.", file=sys.stderr)
    if mode == "bad-inventory":
        print("unexpected format")
        sys.exit(0)
    print("[colab] Notice: test")
    if config.exists():
        raw = json.loads(config.read_text())
        if raw:
            name, entry = next(iter(raw.items()))
            endpoint = entry["endpoint"]
        else:
            name, endpoint = "?", ""
    else:
        name, endpoint = "?", ""
    active = [p.name[3:] for p in sorted(root.glob("vm-*"))]
    if not active:
        print("[colab] No active sessions found on server.")
        sys.exit(0)
    for ep in active:
        label = name if endpoint == ep else "?"
        print(f"[{label}] {ep} | Hardware: L4 | Shape: Standard | Variant: GPU")
elif verb == "exec":
    _ = sys.stdin.read()
    count_file = root / "exec-count"
    n = int(count_file.read_text()) + 1 if count_file.exists() else 1
    count_file.write_text(str(n))
    if mode == "hold-probe":
        (root / "probe-in-flight").touch()
        end = time.monotonic() + 10
        while not (root / "release-probe").exists() and time.monotonic() < end:
            time.sleep(0.02)
        print("KA_OK")
        sys.exit(0)
    if mode == "slow-probe":
        time.sleep(5)
        print("KA_OK")
        sys.exit(0)
    if mode == "orphan-child":
        marker = str(root / "delayed-child-marker")
        child_code = (
            "import signal, time, pathlib; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "time.sleep(0.5); "
            f"pathlib.Path({marker!r}).write_text('ALIVE')"
        )
        subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        def on_term(*_):
            sys.exit(0)
        signal.signal(signal.SIGTERM, on_term)
        time.sleep(5)
        sys.exit(0)
    if mode == "auth-eof":
        print("To authorize colab-cli, visit this URL in any browser:", file=sys.stderr)
        print("EOFError: PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "http-401":
        print("Backend returned HTTP 401 PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "http-403":
        print("Backend returned HTTP 403 PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "live-404":
        print("Kernel error HTTP 404 PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "live-lost-prune":
        # Simulate colab-cli 0.8.1 pruning private probe config on kernel 404 while VM stays live.
        config.write_text("{}")
        print("[colab] Session 'sess-1' appears to be lost (404/401). PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "lost-mid-hold":
        vm = root / "vm-ep1"
        if vm.exists():
            vm.unlink()
        print("[colab] Session 'sess-1' appears to be lost (404/401). PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    if mode == "timeout-then-recover" and n <= 2:
        time.sleep(5)
        sys.exit(0)
    if mode in ("always-fail", "slow-failure-sessions"):
        print("Temporary kernel error PRIVATE_TEST_OUTPUT", file=sys.stderr)
        sys.exit(1)
    print("KA_OK")
elif verb == "status":
    print("[sess-1] ep1 | Hardware: L4 | Shape: Standard | Variant: GPU | Status: IDLE")
elif verb == "stop":
    assert args[0] == "-s"
    if mode != "unverified-release":
        vm = root / f"vm-{args[1]}"
        if vm.exists():
            vm.unlink()
else:
    sys.exit(1)
'''


class HoldConfigTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((SKILL / "config.json").read_text())

    def test_default_hold_config_is_valid(self):
        parsed = hold.parse_hold(self.cfg)
        self.assertEqual(parsed["mode"], "exec")
        self.assertEqual((parsed["ttl_s"], parsed["grace_s"]), (1500, 300))
        self.assertEqual((parsed["interval_s"], parsed["jitter_s"]), (240, 30))
        self.assertEqual((parsed["probe_timeout_s"], parsed["max_consecutive_failures"]), (40, 4))
        self.assertEqual((parsed["on_expire"], parsed["skip_if_busy"]), ("release", True))

    def test_invalid_hold_values_rejected(self):
        bad_cases = [
            {"mode": "ssh"},
            {"on_expire": "kill"},
            {"ttl_s": 0},
            {"ttl_s": True},
            {"grace_s": -1},
            {"grace_s": False},
            {"interval_s": 30, "jitter_s": 30},
            {"probe_timeout_s": 0},
            {"max_consecutive_failures": 0},
            {"skip_if_busy": "yes"},
            {"extra_field": 1},
        ]
        for patch in bad_cases:
            with self.subTest(patch=patch):
                cfg = json.loads(json.dumps(self.cfg))
                cfg["hold"].update(patch)
                with self.assertRaises(ValueError):
                    hold.parse_hold(cfg)

    def test_parse_last_execution_ts(self):
        stamp = "2026-12-19 12:55:24"
        expected = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()
        self.assertEqual(hold.parse_last_execution_ts(["stdin", None, stamp]), expected)
        for bad in (None, [], ["stdin"], ["stdin", None, "not-a-date"]):
            self.assertIsNone(hold.parse_last_execution_ts(bad))

    def test_sync_probe_config_isolates_and_preserves_fresher_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "caller.json"
            dst = root / "probe-cli.json"
            caller_data = {
                "sess-1": {
                    "name": "sess-1",
                    "endpoint": "ep1",
                    "kernel_id": "k1",
                    "token": "old-tok",
                    "url": "https://old",
                    "token_expires_at": "2026-12-19T05:00:00Z",
                    "running": "exec(train.py)",
                }
            }
            src.write_text(json.dumps(caller_data))
            before = src.read_bytes()

            hold.sync_probe_config(src, dst, "sess-1")
            self.assertEqual(src.read_bytes(), before)
            self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o600)
            copied = json.loads(dst.read_text())["sess-1"]
            self.assertIsNone(copied["running"])

            # Simulate colab-cli refreshing token in dst.
            copied["token"] = "new-tok"
            copied["token_expires_at"] = "2026-12-19T06:00:00Z"
            dst.write_text(json.dumps({"sess-1": copied}))

            hold.sync_probe_config(src, dst, "sess-1")
            refreshed = json.loads(dst.read_text())["sess-1"]
            self.assertEqual(refreshed["token"], "new-tok")
            self.assertEqual(src.read_bytes(), before)


class HoldCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "hold-run-PRIVATE-SENTINEL"
        self.session_cfg = self.root / "caller-cli.json"
        self.session_name = "sess-1"
        fake = self.root / "colab"
        fake.write_text("#!" + sys.executable + "\n" + FAKE)
        fake.chmod(0o700)
        (self.root / "vm-ep1").touch()
        self.write_caller_config(last_execution=["stdin", None, "2026-12-19 00:00:00"])

    def write_caller_config(self, *, running=None, last_execution=None):
        data = {
            self.session_name: {
                "name": self.session_name,
                "endpoint": "ep1",
                "token": "SECRET_TOKEN_VALUE",
                "url": "https://private.example",
                "token_expires_at": "2026-12-19T12:00:00Z",
                "kernel_id": "kern-1",
                "running": running,
                "last_execution": last_execution,
            }
        }
        self.session_cfg.write_text(json.dumps(data, indent=2))

    def env(self, mode):
        return dict(os.environ, PATH=str(self.root), FAKE_ROOT=str(self.root), TEST_MODE=mode)

    def start_cmd(self, *extra):
        return [
            sys.executable, "-B", str(ENTRY), "start",
            "--run-dir", str(self.run_dir),
            "--session-config", str(self.session_cfg),
            "--session", self.session_name,
            *extra,
        ]

    def cmd(self, action, *extra):
        return [sys.executable, "-B", str(ENTRY), action, "--run-dir", str(self.run_dir), *extra]

    def calls(self, verb=None):
        path = self.root / "calls"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return rows if verb is None else [r for r in rows if r[0] == verb]

    def reset_fake_state(self):
        for name in ("calls", "exec-count", "sessions-count", "expiry-sessions-paused",
                     "resume-expiry-sessions", "probe-in-flight", "release-probe"):
            p = self.root / name
            if p.exists():
                p.unlink()
        (self.root / "vm-ep1").touch()
        self.write_caller_config(last_execution=["stdin", None, "2026-12-19 00:00:00"])

    def assert_redacted(self, text):
        for secret in ("SECRET_TOKEN_VALUE", "PRIVATE_TEST_OUTPUT", "ep1",
                       self.session_name, str(self.session_cfg), str(self.run_dir),
                       "PRIVATE-SENTINEL", "https://private.example"):
            self.assertNotIn(secret, text)

    def test_two_stage_lease_probes_enters_grace_and_auto_releases(self):
        before = self.session_cfg.read_bytes()
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "2", "--grace-s", "1", "--interval-s", "1", "--jitter-s", "0"),
            env=self.env("ok"), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assert_redacted(proc.stdout + proc.stderr)
        reports = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(reports[0]["phase"], "active")
        self.assertTrue(any(r["phase"] == "grace" and not r["done"] for r in reports))
        final = reports[-1]
        self.assertTrue(final["done"])
        self.assertEqual(final["stop"], "expired_released")
        self.assertTrue(final["released"])
        self.assertGreaterEqual(final["probes_ok"], 1)
        self.assertEqual(self.calls("stop"), [["stop", "-s", "ep1"]])
        self.assertFalse((self.root / "vm-ep1").exists())
        self.assertEqual(self.session_cfg.read_bytes(), before)
        self.assertFalse((self.run_dir / "probe-cli.json").exists())

        status_proc = subprocess.run(self.cmd("status"), env=self.env("ok"),
                                     check=True, capture_output=True, text=True, timeout=5)
        self.assert_redacted(status_proc.stdout)
        self.assertEqual(json.loads(status_proc.stdout)["stop"], "expired_released")

    def test_auto_release_rechecks_activity_and_controls_after_inventory_query(self):
        for action in ("activity", "renew", "stop"):
            with self.subTest(action=action):
                self.reset_fake_state()
                self.run_dir = self.root / f"p1-1-{action}"
                env = self.env("pause-expiry-sessions")
                with subprocess.Popen(
                    self.start_cmd("--ttl-s", "1", "--grace-s", "1", "--interval-s", "4", "--jitter-s", "0"),
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as proc:
                    end = time.monotonic() + 8
                    while time.monotonic() < end and not (self.root / "expiry-sessions-paused").exists():
                        time.sleep(0.02)
                    self.assertTrue((self.root / "expiry-sessions-paused").exists())

                    ctrl_proc = None
                    if action == "activity":
                        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        self.write_caller_config(running="exec(rework.py)", last_execution=["rework.py", None, stamp])
                    elif action == "renew":
                        ctrl_proc = subprocess.Popen(
                            self.cmd("renew", "--add-s", "10"),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        )
                        end2 = time.monotonic() + 3
                        while time.monotonic() < end2 and not (self.run_dir / "control.json").exists():
                            time.sleep(0.02)
                    else:
                        ctrl_proc = subprocess.Popen(
                            self.cmd("stop"),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        )
                        end2 = time.monotonic() + 3
                        while time.monotonic() < end2 and not (self.run_dir / "control.json").exists():
                            time.sleep(0.02)

                    (self.root / "resume-expiry-sessions").touch()

                    if action == "renew":
                        r_out, r_err = ctrl_proc.communicate(timeout=8)
                        self.assertEqual(ctrl_proc.returncode, 0, (r_out, r_err))
                        self.assertEqual(json.loads(r_out)["phase"], "active")
                        # Stop cleanly without releasing to finish the renewed lease.
                        stop_done = subprocess.run(self.cmd("stop"), env=env,
                                                   capture_output=True, text=True, timeout=8)
                        self.assertEqual(stop_done.returncode, 0, stop_done.stderr)
                    elif ctrl_proc is not None:
                        c_out, c_err = ctrl_proc.communicate(timeout=8)
                        self.assertEqual(ctrl_proc.returncode, 0, (c_out, c_err))

                    out, err = proc.communicate(timeout=10)

                self.assertEqual(proc.returncode, 0, (out, err))
                self.assertEqual(self.calls("stop"), [])
                self.assertTrue((self.root / "vm-ep1").exists())
                final = json.loads(out.splitlines()[-1])
                if action == "activity":
                    self.assertEqual(final["stop"], "expired_active")
                else:
                    self.assertEqual(final["stop"], "user_stop")

    def test_control_commands_ack_and_reject_completed_or_concurrent(self):
        # 1) stop --release against unverified-release returns Exit 2 to BOTH caller and controller.
        env_unv = self.env("unverified-release")
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "20", "--grace-s", "5", "--interval-s", "10", "--jitter-s", "0"),
            env=env_unv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 5
            while time.monotonic() < end and not (self.run_dir / "hold-state.json").exists():
                time.sleep(0.02)
            stop_proc = subprocess.run(self.cmd("stop", "--release"), env=env_unv,
                                       capture_output=True, text=True, timeout=10)
            out, err = proc.communicate(timeout=10)
        self.assertEqual(stop_proc.returncode, 2, (stop_proc.stdout, stop_proc.stderr))
        self.assertEqual(proc.returncode, 2, (out, err))
        self.assertEqual(json.loads(stop_proc.stdout)["stop"], "release_unverified")
        self.assertTrue((self.root / "vm-ep1").exists())

        # 2) Controls against a completed lease fail with Exit 2 and redact paths.
        for command in (self.cmd("renew", "--add-s", "5"), self.cmd("stop", "--release")):
            res = subprocess.run(command, env=env_unv, capture_output=True, text=True, timeout=5)
            self.assertEqual(res.returncode, 2)
            self.assert_redacted(res.stdout + res.stderr)

        # 3) Concurrent second renewal while a probe holds control.json open is explicitly rejected.
        self.reset_fake_state()
        self.run_dir = self.root / "concurrent-renew"
        env_hold = self.env("hold-probe")
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "10", "--grace-s", "2", "--interval-s", "1", "--jitter-s", "0"),
            env=env_hold, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 6
            while time.monotonic() < end and not (self.root / "probe-in-flight").exists():
                time.sleep(0.02)
            self.assertTrue((self.root / "probe-in-flight").exists())

            first_renew = subprocess.Popen(
                self.cmd("renew", "--add-s", "2"),
                env=env_hold, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            end2 = time.monotonic() + 3
            while time.monotonic() < end2 and not (self.run_dir / "control.json").exists():
                time.sleep(0.02)
            second_renew = subprocess.run(
                self.cmd("renew", "--add-s", "1"),
                env=env_hold, capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(second_renew.returncode, 2)
            self.assertIn("pending", second_renew.stderr.lower())

            (self.root / "release-probe").touch()
            r1_out, r1_err = first_renew.communicate(timeout=8)
            self.assertEqual(first_renew.returncode, 0, (r1_out, r1_err))
            self.assertEqual(json.loads(r1_out)["active_until_s"], 12.0)

            stop_done = subprocess.run(self.cmd("stop"), env=env_hold,
                                       capture_output=True, text=True, timeout=8)
            self.assertEqual(stop_done.returncode, 0, stop_done.stderr)
            proc.communicate(timeout=8)

    def test_probe_errors_respect_http_auth_and_server_liveness(self):
        for mode in ("http-401", "http-403"):
            with self.subTest(mode=mode):
                self.reset_fake_state()
                self.run_dir = self.root / f"run-{mode}"
                proc = subprocess.run(
                    self.start_cmd("--ttl-s", "20", "--grace-s", "0", "--interval-s", "1",
                                   "--jitter-s", "0", "--max-consecutive-failures", "2"),
                    env=self.env(mode), capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
                final = json.loads(proc.stdout.splitlines()[-1])
                self.assertEqual(final["stop"], "auth_failed")
                self.assertEqual(final["probes_failed"], 1)

        for mode in ("live-404", "live-lost-prune"):
            with self.subTest(mode=mode):
                self.reset_fake_state()
                self.run_dir = self.root / f"run-{mode}"
                proc = subprocess.run(
                    self.start_cmd("--ttl-s", "20", "--grace-s", "0", "--interval-s", "1",
                                   "--jitter-s", "0", "--max-consecutive-failures", "2"),
                    env=self.env(mode), capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
                final = json.loads(proc.stdout.splitlines()[-1])
                # Endpoint stayed alive in server inventory -> transient probe_failures, NOT session_lost.
                self.assertEqual(final["stop"], "probe_failures")
                self.assertEqual(final["probes_failed"], 2)

    def test_grace_window_preserved_for_stop_probe_and_bounded_probes(self):
        # 1) stop_probe honors grace_s and allows renew during grace.
        env_ok = self.env("ok")
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "1", "--grace-s", "4", "--interval-s", "1",
                           "--jitter-s", "0", "--on-expire", "stop_probe"),
            env=env_ok, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 5
            while time.monotonic() < end:
                st = self.run_dir / "hold-state.json"
                if st.exists() and json.loads(st.read_text()).get("phase") == "grace":
                    break
                time.sleep(0.05)
            self.assertEqual(json.loads((self.run_dir / "hold-state.json").read_text())["phase"], "grace")
            ren = subprocess.run(self.cmd("renew", "--add-s", "1"), env=env_ok,
                                 capture_output=True, text=True, timeout=5)
            self.assertEqual(ren.returncode, 0, ren.stderr)
            self.assertEqual(json.loads(ren.stdout)["phase"], "active")
            stop_done = subprocess.run(self.cmd("stop"), env=env_ok,
                                       capture_output=True, text=True, timeout=5)
            self.assertEqual(stop_done.returncode, 0)
            out, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, (out, err))
        self.assertEqual(self.calls("stop"), [])

        # 2) Slow probe bounded by remaining active window cannot eat the grace window.
        self.reset_fake_state()
        self.run_dir = self.root / "bounded-probe-grace"
        env_slow = self.env("slow-probe")
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "2", "--grace-s", "3", "--interval-s", "1",
                           "--jitter-s", "0", "--probe-timeout-s", "10"),
            env=env_slow, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 6
            while time.monotonic() < end:
                st = self.run_dir / "hold-state.json"
                if st.exists() and json.loads(st.read_text()).get("phase") == "grace":
                    break
                time.sleep(0.05)
            grace_state = json.loads((self.run_dir / "hold-state.json").read_text())
            self.assertEqual(grace_state["phase"], "grace")
            self.assertGreater(grace_state["expire_at_s"], grace_state["elapsed_s"])
            ren = subprocess.run(self.cmd("renew", "--add-s", "5"), env=env_slow,
                                 capture_output=True, text=True, timeout=5)
            self.assertEqual(ren.returncode, 0, ren.stderr)
            stop_done = subprocess.run(self.cmd("stop"), env=env_slow,
                                       capture_output=True, text=True, timeout=5)
            self.assertEqual(stop_done.returncode, 0)
            out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, (out, err))
        self.assertEqual(self.calls("stop"), [])

    def test_timeout_cleanup_kills_surviving_child_process_group(self):
        old_path = os.environ.get("PATH", "")
        old_root = os.environ.get("FAKE_ROOT")
        old_mode = os.environ.get("TEST_MODE")
        os.environ["PATH"] = str(self.root)
        os.environ["FAKE_ROOT"] = str(self.root)
        os.environ["TEST_MODE"] = "orphan-child"
        try:
            code, _, err = asyncio.run(
                hold.run_cli(self.session_cfg, "exec", "-s", self.session_name,
                             input_text="x\n", timeout=0.35, term_grace=0.15)
            )
        finally:
            os.environ["PATH"] = old_path
            if old_root is None:
                os.environ.pop("FAKE_ROOT", None)
            else:
                os.environ["FAKE_ROOT"] = old_root
            if old_mode is None:
                os.environ.pop("TEST_MODE", None)
            else:
                os.environ["TEST_MODE"] = old_mode
        self.assertIsNone(code)
        self.assertEqual(err, "TIMEOUT")
        time.sleep(0.75)
        self.assertFalse((self.root / "delayed-child-marker").exists())

    def test_failed_probe_slow_inventory_cannot_extend_lease_and_allows_grace_renew(self):
        # 1) No renewal: delayed failure-path sessions lookup is capped by active_until_s
        #    and cannot push expire_at_s past the initial ttl_s + grace_s (3.0s).
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "2", "--grace-s", "1", "--interval-s", "1", "--jitter-s", "0"),
            env=self.env("slow-failure-sessions"), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        reports = [json.loads(line) for line in proc.stdout.splitlines()]
        initial_expiry = reports[0]["expire_at_s"]
        grace_reports = [r for r in reports if r["phase"] == "grace" and not r["done"]]
        self.assertEqual(len(grace_reports), 1)
        self.assertEqual(grace_reports[0]["expire_at_s"], initial_expiry)
        self.assertLess(grace_reports[0]["elapsed_s"], initial_expiry)
        final = reports[-1]
        self.assertEqual(final["expire_at_s"], initial_expiry)
        self.assertEqual(final["stop"], "expired_released")
        self.assertTrue(final["released"])

        # 2) Renewal during grace still succeeds after a bounded failure-path lookup.
        self.reset_fake_state()
        self.run_dir = self.root / "slow-failure-sessions-renew"
        env = self.env("slow-failure-sessions")
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "2", "--grace-s", "3", "--interval-s", "1", "--jitter-s", "0"),
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 6
            while time.monotonic() < end:
                st = self.run_dir / "hold-state.json"
                if st.exists() and json.loads(st.read_text()).get("phase") == "grace":
                    break
                time.sleep(0.05)
            grace_state = json.loads((self.run_dir / "hold-state.json").read_text())
            self.assertEqual(grace_state["phase"], "grace")
            self.assertEqual(grace_state["expire_at_s"], 5.0)
            ren = subprocess.run(self.cmd("renew", "--add-s", "5"), env=env,
                                 capture_output=True, text=True, timeout=5)
            self.assertEqual(ren.returncode, 0, ren.stderr)
            self.assertEqual(json.loads(ren.stdout)["phase"], "active")
            stop_done = subprocess.run(self.cmd("stop"), env=env,
                                       capture_output=True, text=True, timeout=5)
            self.assertEqual(stop_done.returncode, 0, stop_done.stderr)
            out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, (out, err))
        self.assertEqual(self.calls("stop"), [])

    def test_status_error_before_state_exists_omits_private_path(self):
        self.run_dir.mkdir(mode=0o700)
        proc = subprocess.run(self.cmd("status"), env=self.env("ok"),
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)
        self.assert_redacted(proc.stdout + proc.stderr)
        missing_cfg = self.root / "missing-PRIVATE-SENTINEL.json"
        proc_cfg = subprocess.run(
            self.start_cmd("--config", str(missing_cfg)),
            env=self.env("ok"), capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(proc_cfg.returncode, 2)
        self.assertNotIn("Traceback", proc_cfg.stderr)
        self.assert_redacted(proc_cfg.stdout + proc_cfg.stderr)

    def test_on_expire_stop_probe_keeps_gpu_intact(self):
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "1", "--grace-s", "1", "--interval-s", "1",
                           "--jitter-s", "0", "--on-expire", "stop_probe"),
            env=self.env("ok"), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reports = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertTrue(any(r["phase"] == "grace" and not r["done"] for r in reports))
        final = reports[-1]
        self.assertEqual(final["stop"], "expired_stop_probe")
        self.assertFalse(final["released"])
        self.assertEqual(self.calls("stop"), [])
        self.assertTrue((self.root / "vm-ep1").exists())

    def test_grace_release_skipped_when_caller_becomes_active(self):
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "1", "--grace-s", "2", "--interval-s", "1", "--jitter-s", "0"),
            env=self.env("ok"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 5
            while time.monotonic() < end and not (self.run_dir / "hold-state.json").exists():
                time.sleep(0.05)
            now_stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.write_caller_config(running="exec(rework.py)", last_execution=["rework.py", None, now_stamp])
            out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, (out, err))
        final = json.loads(out.splitlines()[-1])
        self.assertEqual(final["stop"], "expired_active")
        self.assertFalse(final["released"])
        self.assertEqual(self.calls("stop"), [])
        self.assertTrue((self.root / "vm-ep1").exists())

    def test_skip_if_busy_avoids_exec_while_caller_running(self):
        self.write_caller_config(running="exec(train.py)", last_execution=["train.py", None, "2026-12-19 00:00:00"])
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "2", "--grace-s", "0", "--interval-s", "1",
                           "--jitter-s", "0", "--on-expire", "stop_probe"),
            env=self.env("ok"), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        final = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(final["probes_ok"], 0)
        self.assertGreaterEqual(final["probes_skipped"], 1)
        self.assertEqual(self.calls("exec"), [])

    def test_transient_timeouts_recover_while_vm_alive(self):
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "7", "--grace-s", "0", "--interval-s", "1", "--jitter-s", "0",
                           "--probe-timeout-s", "1", "--max-consecutive-failures", "4",
                           "--on-expire", "stop_probe"),
            env=self.env("timeout-then-recover"), capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        final = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(final["probes_failed"], 2)
        self.assertGreaterEqual(final["probes_ok"], 1)
        self.assertEqual(final["consecutive_failures"], 0)
        self.assertEqual(final["stop"], "expired_stop_probe")

    def test_consecutive_probe_failures_stop_without_killing_vm(self):
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "20", "--grace-s", "0", "--interval-s", "1", "--jitter-s", "0",
                           "--max-consecutive-failures", "2"),
            env=self.env("always-fail"), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
        final = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(final["stop"], "probe_failures")
        self.assertEqual(final["probes_failed"], 2)
        self.assertEqual(self.calls("stop"), [])
        self.assertTrue((self.root / "vm-ep1").exists())

    def test_session_lost_and_auth_eof_stop_immediately(self):
        for mode, expected_stop in (("lost-mid-hold", "session_lost"), ("auth-eof", "auth_failed")):
            with self.subTest(mode=mode):
                self.reset_fake_state()
                self.run_dir = self.root / f"run-{mode}"
                proc = subprocess.run(
                    self.start_cmd("--ttl-s", "20", "--grace-s", "0", "--interval-s", "1", "--jitter-s", "0"),
                    env=self.env(mode), capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
                self.assert_redacted(proc.stdout + proc.stderr)
                final = json.loads(proc.stdout.splitlines()[-1])
                self.assertEqual(final["stop"], expected_stop)
                self.assertEqual(final["probes_failed"], 1)

    def test_renew_during_grace_returns_to_active_and_stop_releases(self):
        with subprocess.Popen(
            self.start_cmd("--ttl-s", "1", "--grace-s", "6", "--interval-s", "1", "--jitter-s", "0"),
            env=self.env("ok"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            end = time.monotonic() + 6
            while time.monotonic() < end:
                state_path = self.run_dir / "hold-state.json"
                if state_path.exists() and json.loads(state_path.read_text()).get("phase") == "grace":
                    break
                time.sleep(0.05)
            ren = subprocess.run(self.cmd("renew", "--add-s", "10"), env=self.env("ok"),
                                 capture_output=True, text=True, timeout=5)
            self.assertEqual(ren.returncode, 0, ren.stderr)
            self.assertEqual(json.loads(ren.stdout)["phase"], "active")
            stop_proc = subprocess.run(self.cmd("stop", "--release"), env=self.env("ok"),
                                       capture_output=True, text=True, timeout=8)
            self.assertEqual(stop_proc.returncode, 0, stop_proc.stderr)
            self.assertEqual(json.loads(stop_proc.stdout)["stop"], "user_released")
            out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, (out, err))
        final = json.loads(out.splitlines()[-1])
        self.assertEqual(final["renews"], 1)
        self.assertEqual(final["stop"], "user_released")
        self.assertTrue(final["released"])
        self.assertFalse((self.root / "vm-ep1").exists())

    def test_unverified_release_returns_exit_2(self):
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "1", "--grace-s", "0", "--interval-s", "1", "--jitter-s", "0"),
            env=self.env("unverified-release"), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
        final = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(final["stop"], "release_unverified")
        self.assertFalse(final["released"])

    def test_status_mode_uses_status_without_exec(self):
        proc = subprocess.run(
            self.start_cmd("--mode", "status", "--ttl-s", "2", "--grace-s", "0",
                           "--interval-s", "1", "--jitter-s", "0", "--on-expire", "stop_probe"),
            env=self.env("stderr-warning"), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        final = json.loads(proc.stdout.splitlines()[-1])
        self.assertGreaterEqual(final["probes_ok"], 1)
        self.assertEqual(self.calls("exec"), [])
        self.assertGreaterEqual(len(self.calls("status")), 1)

    def test_cli_validation_errors_fail_before_creating_run_dir(self):
        bad_cmds = [
            self.start_cmd("--ttl-s", "0"),
            self.start_cmd("--ttl-s", "10", "--ttl-min", "1"),
            self.cmd("stop"),
            self.cmd("renew", "--add-s", "10"),
            self.cmd("status"),
        ]
        for command in bad_cmds:
            with self.subTest(command=command):
                proc = subprocess.run(command, env=self.env("ok"),
                                      capture_output=True, text=True, timeout=5)
                self.assertEqual(proc.returncode, 2)
                self.assertNotIn("Traceback", proc.stderr)
                self.assert_redacted(proc.stdout + proc.stderr)
                self.assertFalse(self.run_dir.exists())

    def test_colab_cli_env_override_and_validation(self):
        alt = self.root / "venv-bin" / "custom-colab"
        alt.parent.mkdir()
        alt.write_text((self.root / "colab").read_text())
        alt.chmod(0o700)

        env = dict(os.environ, PATH="", COLAB_CLI=str(alt), FAKE_ROOT=str(self.root), TEST_MODE="ok")
        proc = subprocess.run(
            self.start_cmd("--mode", "status", "--ttl-s", "2", "--grace-s", "0",
                           "--interval-s", "1", "--jitter-s", "0", "--on-expire", "stop_probe"),
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertGreaterEqual(json.loads(proc.stdout.splitlines()[-1])["probes_ok"], 1)

        self.run_dir = self.root / "hold-run-bad-cli"
        bad_env = dict(os.environ, PATH="", COLAB_CLI="/private/secret/missing-colab",
                       FAKE_ROOT=str(self.root), TEST_MODE="ok")
        bad = subprocess.run(self.start_cmd("--ttl-s", "1", "--grace-s", "0"),
                             env=bad_env, capture_output=True, text=True, timeout=5)
        self.assertEqual(bad.returncode, 2, (bad.stdout, bad.stderr))
        self.assertIn("COLAB_CLI", bad.stderr)
        self.assertNotIn("/private/secret/missing-colab", bad.stderr)
        self.assertFalse(self.run_dir.exists())


if __name__ == "__main__":
    unittest.main()
