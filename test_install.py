"""Exercise the real launchers with an isolated home and a local Pi stand-in."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

INSTALL = Path(__file__).resolve().with_name("install.sh")


class Installation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.bin = self.root / ".local/bin"
        self.share = self.root / ".local/share/pi-tools"
        self.env = dict(os.environ, HOME=str(self.root),
                        PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        self.env.pop("CODEX_THREAD_ID", None)
        self.env.pop("PI_CODING_AGENT_DIR", None)
        self.env.pop("PI_CODING_AGENT_SESSION_DIR", None)
        self.cli("sh", INSTALL)

    def cli(self, *args, expected=0):
        result = subprocess.run(args, cwd=self.root, env=self.env, capture_output=True,
                                text=True, timeout=30)
        if result.returncode != expected:
            for log in self.root.glob("tmp/pi/tasks/*/logs/*.log"):
                print(log.read_text()[-1200:])
        self.assertEqual(result.returncode, expected, (args, result.stdout, result.stderr))
        return result.stdout

    def test_upgrade(self):
        self.cli("sh", INSTALL, expected=1)
        # Earlier versions shipped neither the skill nor the Godot example.
        (self.share / "skills").rename(self.root / "unused-skills")
        (self.share / "godot-project.md").unlink()
        (self.bin / "pi-task").unlink()
        (self.share / "pi_task.py").unlink()
        (self.share / "README.md").write_text("custom")
        (self.share / "AGENTS.md").write_text("local instructions")
        self.cli("sh", INSTALL, "--upgrade")
        self.assertTrue((self.share / "skills/pi-delegation/agents/openai.yaml").is_file())
        self.assertTrue((self.share / "godot-project.md").is_file())
        self.assertEqual((self.share / "AGENTS.md").read_text(), "local instructions")
        self.assertEqual(next(self.share.glob("backup.*/README.md")).read_text(), "custom")
        for name in ("task", "usage", "evidence"):
            self.assertEqual((self.bin / f"pi-{name}").stat().st_mode & 0o777, 0o700)
            self.cli(f"pi-{name}", "--help")
        (self.bin / "pi-task").write_text("unrelated")
        self.cli("sh", INSTALL, "--upgrade", expected=1)
        self.assertEqual((self.bin / "pi-task").read_text(), "unrelated")

    def test_skill_is_opt_in_and_upgrades_through_user_link(self):
        user_skills = self.root / ".agents/skills"
        policy = self.root / ".codex/AGENTS.md"
        self.assertFalse(user_skills.exists())
        self.assertFalse(policy.exists())
        policy.parent.mkdir()
        policy.write_text("Personal instructions")
        user_skills.mkdir(parents=True)
        skill = self.share / "skills/pi-delegation"
        link = user_skills / skill.name
        link.symlink_to(skill, target_is_directory=True)
        files = ("SKILL.md", "agents/openai.yaml")
        for name in files:
            self.assertEqual((link / name).read_bytes(),
                             (INSTALL.parent / "skills/pi-delegation" / name).read_bytes())
            (link / name).write_text("previous version")
        self.cli("sh", INSTALL, "--upgrade")
        self.assertEqual(policy.read_text(), "Personal instructions")
        self.assertTrue(link.is_symlink())
        backup = next(self.share.glob("backup.*"))
        for name in files:
            rel = Path("skills/pi-delegation") / name
            self.assertEqual((backup / rel).read_text(), "previous version")
            self.assertEqual((link / name).read_bytes(), (INSTALL.parent / rel).read_bytes())
            self.assertEqual((link / name).stat().st_mode & 0o777, 0o600)
        for name in ("delegation.md", "godot-project.md", "worker.md"):
            self.assertEqual((self.share / name).read_bytes(), (INSTALL.parent / name).read_bytes())

    def test_upgrade_rejects_redirected_skill_directory(self):
        agents = self.share / "skills/pi-delegation/agents"
        agents.rename(self.root / "saved")
        agents.symlink_to(self.root, target_is_directory=True)
        self.cli("sh", INSTALL, "--upgrade", expected=1)
        self.assertFalse((self.root / "openai.yaml").exists())

    def test_task_accounting(self):
        fake = self.bin / "pi"
        fake.write_text("""#!/usr/bin/env python3
import datetime, json, pathlib, subprocess, sys
session = sys.argv[sys.argv.index("--session-id") + 1]
assert session in sys.argv[-1] and "worker.md" in sys.argv[-1]
folder = pathlib.Path.home() / ".pi/agent/sessions/fake"
folder.mkdir(parents=True, exist_ok=True)
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
with (folder / ("sample_" + session + ".jsonl")).open("a") as f:
    print(json.dumps(dict(type="message", timestamp=now, message=dict(role="assistant",
        usage=dict(input=11, cacheRead=2, cacheWrite=0, output=3)))), file=f)
subprocess.run(["pi-evidence", "run", session, "unit", "--scope", "src",
                "--", "echo", "passed"], check=True)
print('PI_TASK_REPORT {"outcome":"complete","summary":"tested","changed":[],"labels":["unit"],"remaining":[]}')
""")
        fake.chmod(0o700)
        (self.root / "src").mkdir()
        (self.root / "src/example").write_text("tested")
        rollout = self.root / "rollout.jsonl"
        plan = dict(objective="Check CLI wiring", codex=str(rollout),
                    workers=[dict(name="alpha", owns=["src"], brief="Test src", checks=[
                        dict(label="unit", argv=["echo", "passed"], scopes=["src"],
                             coverage={"files": ["src/example"]}, baseline=None)])])
        (self.root / "plan.json").write_text(json.dumps(plan))
        rollout.touch()
        self.cli("pi-task", "start", "demo", "--plan", "plan.json")
        self.cli("pi-task", "wait", "demo")
        self.cli("pi-task", "phase", "demo", "acceptance")
        self.assertIn("status: PASS", self.cli("pi-task", "verify", "demo"))
        self.cli("pi-task", "decide", "demo", "alpha", "accepted", "--reason", "Inspected output")
        self.cli("pi-task", "phase", "demo", "integration")
        self.cli("pi-task", "finish", "demo")
        manifest = json.loads((self.root / "tmp/pi/tasks/demo/manifest.json").read_text())
        session = manifest["workers"]["alpha"]["session_id"]
        self.cli("pi-evidence", "verify", session, "unit")
        check = dict(task=session, label="unit", argv=["echo", "passed"], scopes=["src"],
                     coverage={"files": ["src/example"]}, baseline=None)
        (self.root / "checks.json").write_text(json.dumps({"schema": 1, "checks": [check]}))
        batch = json.loads(self.cli("pi-evidence", "batch", "checks.json", "--json"))
        self.assertEqual(batch["status"], "pass")
        self.assertIn(session, (self.root / batch["markdown"]).read_text())
        (self.root / "src/example").write_text("later edit")
        self.assertIn("evidence=fail acceptance=stale", self.cli("pi-task", "report", "demo"))
        self.assertIn("stale source", self.cli("pi-evidence", "verify", session, "unit", expected=1))
        stale = json.loads(self.cli("pi-evidence", "batch", "checks.json", "--json", expected=1))
        self.assertEqual(stale["status"], "fail")
        with rollout.open("w") as f:
            for stamp, count in [("2020-01-01T00:00:00Z", 1), (manifest["started_at"], 9)]:
                usage = dict(input_tokens=count, cached_input_tokens=0, output_tokens=count)
                payload = dict(type="token_count", info=dict(total_token_usage=usage))
                print(json.dumps(dict(type="event_msg", timestamp=stamp, payload=payload)), file=f)
        report = json.loads(self.cli("pi-usage", "--task", "demo", "--by-phase"))
        self.assertEqual(report["pi"]["totals"]["input_tokens"], 11)
        self.assertEqual(report["codex"]["totals"]["uncached_input_tokens"], 8)

    def test_installed_regression_requires_both_runs(self):
        self.cli("git", "init", "-q")
        implementation = self.root / "counter.py"
        implementation.write_text("def reset(): return 1\n")
        self.cli("git", "add", "counter.py")
        self.cli("git", "-c", "user.name=fixture", "-c", "user.email=a@example.org",
                 "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "old")
        base = self.cli("git", "rev-parse", "HEAD").strip()
        implementation.write_text("def reset(): return 0\n")
        (self.root / "test_counter.py").write_text("""import unittest, counter
class Case(unittest.TestCase):
    def test_reset(self):
        self.assertEqual(counter.reset(), 0, "counter still set")
""")
        check = dict(label="reset", argv=["python3", "-B", "-m", "unittest", "-v", "test_counter"],
                     scopes=["counter.py", "test_counter.py"], baseline=None,
                     regression=dict(runner="unittest", base=base, implementation=["counter.py"],
                                     test="test_reset", failure="counter still set"))
        plan = dict(objective="Verify reset", workers=[
            dict(name="writer", owns=check["scopes"], brief="Verify the focused fix", checks=[check])])
        (self.root / "plan.json").write_text(json.dumps(plan))
        fake = self.bin / "pi"
        fake.write_text(f"""#!/usr/bin/env python3
import json, subprocess, sys
sid = sys.argv[sys.argv.index("--session-id") + 1]
subprocess.run(["pi-evidence", "run", sid, "reset", "--scope", "counter.py", "--scope", "test_counter.py",
                "--regression", "{base}", "--implementation", "counter.py", "--test", "test_reset",
                "--failure", "counter still set", "--", *{check['argv']!r}], check=True)
print("PI_TASK_REPORT", json.dumps(dict(outcome="complete", summary="fixed", changed=[], labels=["reset"], remaining=[])))
""")
        fake.chmod(0o700)
        self.cli("pi-task", "start", "repair", "--plan", "plan.json")
        self.cli("pi-task", "wait", "repair")
        self.assertIn("red exit=1", self.cli("pi-task", "verify", "repair"))
        self.cli("pi-task", "decide", "repair", "writer", "accepted", "--reason", "Inspected both logs")
        self.cli("pi-task", "report", "repair")
        task = self.root / "tmp/pi/tasks/repair"
        self.assertIn("green (0/1 failed)", (task / "handoff.md").read_text())
        sid = json.loads((task / "manifest.json").read_text())["workers"]["writer"]["session_id"]
        self.cli("pi-evidence", "run", sid, "reset", "--scope", "counter.py",
                 "--scope", "test_counter.py", "--", *check["argv"])
        self.assertIn("regression specification mismatch", self.cli("pi-task", "verify", "repair", expected=1))
        self.cli("pi-task", "phase", "repair", "integration", expected=1)
