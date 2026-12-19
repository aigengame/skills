"""Unit and offline CLI-double tests for skills/colab-gpu/scripts/hold.py."""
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
import json, os, sys, time
flag, config, verb, *args = sys.argv[1:]
assert flag == "--config"
config = Path(config)
root = Path(os.environ["FAKE_ROOT"])
mode = os.environ["TEST_MODE"]
with (root / "calls").open("a") as stream:
    stream.write(json.dumps([verb, *args]) + "\n")

if verb == "sessions":
    if mode == "stderr-warning":
        print("Warning: Keyring 'login' is locked.", file=sys.stderr)
    if mode == "bad-inventory":
        print("unexpected format")
        sys.exit(0)
    print("[colab] Notice: test")
    if config.exists():
        raw = json.loads(config.read_text())
        name, entry = next(iter(raw.items()))
        endpoint = entry["endpoint"]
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
    if mode == "auth-eof":
        print("To authorize colab-cli, visit this URL in any browser:", file=sys.stderr)
        print("EOFError: PRIVATE_TEST_OUTPUT", file=sys.stderr)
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
    if mode == "always-fail":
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
        self.run_dir = self.root / "hold-run"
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

    def assert_redacted(self, text):
        for secret in ("SECRET_TOKEN_VALUE", "PRIVATE_TEST_OUTPUT", "ep1",
                       self.session_name, str(self.session_cfg), "https://private.example"):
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
        # Caller's session config must remain untouched and private probe file cleaned up.
        self.assertEqual(self.session_cfg.read_bytes(), before)
        self.assertFalse((self.run_dir / "probe-cli.json").exists())

        status_proc = subprocess.run(self.cmd("status"), env=self.env("ok"),
                                     check=True, capture_output=True, text=True, timeout=5)
        self.assert_redacted(status_proc.stdout)
        self.assertEqual(json.loads(status_proc.stdout)["stop"], "expired_released")

    def test_on_expire_stop_probe_keeps_gpu_intact(self):
        proc = subprocess.run(
            self.start_cmd("--ttl-s", "2", "--grace-s", "5", "--interval-s", "1",
                           "--jitter-s", "0", "--on-expire", "stop_probe"),
            env=self.env("ok"), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        final = json.loads(proc.stdout.splitlines()[-1])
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
            # Simulate caller starting rework during hold/grace window.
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
                self.run_dir = self.root / f"run-{mode}"
                (self.root / "vm-ep1").touch()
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
            subprocess.run(self.cmd("renew", "--add-s", "10"), env=self.env("ok"), check=True, timeout=5)
            end = time.monotonic() + 5
            while time.monotonic() < end:
                state = json.loads((self.run_dir / "hold-state.json").read_text())
                if state["renews"] == 1 and state["phase"] == "active":
                    break
                time.sleep(0.05)
            subprocess.run(self.cmd("stop", "--release"), env=self.env("ok"), check=True, timeout=5)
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
                self.assertFalse(self.run_dir.exists())


if __name__ == "__main__":
    unittest.main()
