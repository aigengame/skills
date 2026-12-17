"""Exercise the installed entry points against a private, offline CLI double."""
from contextlib import ExitStack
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
    if mode == "bad-inventory":
        print("unexpected format")
        sys.exit(0)
    print("[colab] Notice: test")
    if config.exists():
        if mode == "cancel-during-lookup":
            (root / "cancel").touch()
        name, endpoint = config.read_text().split()
    else:
        name, endpoint = "?", ""
    active = ["old", *(p.name[3:] for p in root.glob("vm-*"))]
    for ep in active:
        label = name if endpoint == ep else "?"
        print(f"[{label}] {ep} | Hardware: A100 | Shape: Standard | Variant: GPU")
elif verb == "new":
    assert args[0] == "-s" and args[2] == "--gpu"
    session = args[1]
    n = int(session.split("-")[-1])
    if mode == "rejected":
        print("[colab] Backend rejected accelerator 'A100'.")
        sys.exit(1)
    if mode == "cancel":
        (root / "cancel").touch()
    if mode in ("race", "leak") and n == 1:
        end = time.monotonic() + 8
        while not (root / "vm-ep2").exists() and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.4)
    if mode == "six" and n < 6:
        end = time.monotonic() + 15
        while not (root / "vm-ep6").exists() and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.5)
    ep = "old" if mode == "baseline" else f"ep{n}"
    if ep != "old":
        (root / f"vm-{ep}").touch()
    if mode == "refused-orphan":
        print("[colab] Allocation refused (precondition failed).")
        sys.exit(1)
    if mode != "orphan":
        config.write_text(f"{session} {ep}")
    if mode in ("orphan", "lost-reply", "cancel-during-lookup"):
        print("ReadTimeout: PRIVATE_TEST_OUTPUT")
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

    def invoke(self, mode, code=0):
        self.path.write_text(json.dumps(self.cfg))
        proc = subprocess.run(self.command("start", "--config", str(self.path), "--local"),
                              env=self.environment(mode), capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        self.assertNotIn("PRIVATE_TEST_OUTPUT", proc.stdout + proc.stderr)
        return json.loads(proc.stdout.splitlines()[-1])

    def calls(self, verb):
        calls = (self.directory / "calls").read_text().splitlines()
        return [c for c in map(json.loads, calls) if c[0] == verb]

    def test_real_worker_and_isolated_winner(self):
        env = self.environment("success")
        self.path.write_text(json.dumps(self.cfg))
        with subprocess.Popen(self.command("start", "--config", str(self.path)),
                              env=env, stdout=subprocess.PIPE, text=True) as coordinator:
            end = time.monotonic() + 5
            while not (self.directory / "state.json").exists() and time.monotonic() < end:
                time.sleep(0.05)
            subprocess.run(self.command("worker", "--id", "2"), env=env, check=True, timeout=6)
            out, _ = coordinator.communicate(timeout=6)
        self.assertEqual(coordinator.returncode, 0, out)
        report = json.loads(out.splitlines()[-1])
        winner = report["winner"]
        self.assertEqual(winner["worker"], 2)
        self.assertTrue(Path(winner["config"]).exists())
        self.assertEqual(self.calls("new"), [["new", "-s", winner["session"],
                                              "--gpu", "A100", "--high-mem"]])
        self.assertEqual(self.calls("stop"), [])

    def test_first_reply_wins_late_session_released(self):
        report = self.invoke("race")
        self.assertEqual(report["winner"]["endpoint"], "ep2")
        self.assertEqual((report["starts"], report["released"]), (2, [1]))
        self.assertEqual(self.calls("stop"), [["stop", "-s", "ep1"]])
        self.assertTrue((self.directory / "vm-ep2").exists())

    def test_six_worker_processes_keep_one_session(self):
        env = self.environment("six")
        self.cfg["policy"].update(same_route_gap_s=1, deadline_s=24)
        self.path.write_text(json.dumps(self.cfg))
        with ExitStack() as stack:
            coordinator = stack.enter_context(subprocess.Popen(
                self.command("start", "--config", str(self.path)),
                env=env, stdout=subprocess.PIPE, text=True))
            end = time.monotonic() + 5
            while not (self.directory / "state.json").exists() and time.monotonic() < end:
                time.sleep(0.05)
            workers = [stack.enter_context(subprocess.Popen(
                self.command("worker", "--id", str(i)), env=env)) for i in range(6)]
            out, _ = coordinator.communicate(timeout=30)
            for proc in workers:
                self.assertEqual(proc.wait(timeout=3), 0)
        report = json.loads(out.splitlines()[-1])
        self.assertEqual(coordinator.returncode, 0, out)
        self.assertEqual(report["winner"]["endpoint"], "ep6")
        self.assertEqual(sorted(report["released"]), [1, 2, 3, 4, 5])
        self.assertCountEqual([c[4] for c in self.calls("new")], ["G4", "A100", "L4"] * 2)
        self.assertEqual([p.name for p in self.directory.glob("vm-*")], ["vm-ep6"])

    def test_unverified_release_is_reported(self):
        report = self.invoke("leak", 2)
        self.assertEqual(report["review"], [1])
        self.assertEqual(report["released"], [])
        self.assertEqual(report["winner"]["endpoint"], "ep2")

    def test_unknown_allocation_preserved(self):
        report = self.invoke("orphan", 2)
        self.assertEqual(report["review"], [1])
        self.assertEqual(self.calls("stop"), [])
        self.assertNotIn("PRIVATE_TEST_OUTPUT", (self.directory / "state.json").read_text())

    def test_baseline_protected(self):
        report = self.invoke("baseline", 2)
        self.assertIsNone(report["winner"])
        self.assertFalse(self.calls("stop"))

    def test_cancel_inflight(self):
        report = self.invoke("cancel", 1)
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
        self.cfg["policy"]["order"] = [2]
        self.assertEqual(self.invoke("rejected", 1)["stop"], "no_route")
        self.assertEqual(len(self.calls("new")), 1)
