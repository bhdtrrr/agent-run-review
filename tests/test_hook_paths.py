"""Exercise the installed shell commands, with Raisa's optional root variables unset."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HOOKS = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
SHELL = os.environ.get("AGENT_RUN_REVIEW_TEST_SH") or shutil.which("sh")


@unittest.skipUnless(SHELL, "plugin hooks run under a POSIX shell")
class InstalledHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="review hooks ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = dict(os.environ, HOME=self.home.as_posix(),
                        AGENT_RUN_REVIEW_HOME=(self.home / "state").as_posix(),
                        AGENT_RUN_REVIEW_AUTO_SYNC="0", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        for key in ("PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT", "OH_PERSISTENCE_DIR", "OPENHANDS_SESSION_ID"):
            self.env.pop(key, None)

    def install(self, root):
        shutil.copytree(ROOT / "skills", root / "skills")

    def dispatch(self, event, **payload):
        cmd = HOOKS[event][0]["hooks"][0]["command"]
        data = {"event_type": event, "session_id": "run-review-test", **payload}
        result = subprocess.run([SHELL, "-c", cmd], cwd=self.home, env=self.env, text=True,
                                input=json.dumps(data), capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        return result.stderr

    def check_recording(self):
        self.assertEqual(self.dispatch("SessionStart"), "")
        self.assertEqual(self.dispatch("PreToolUse", tool_name="terminal", tool_input={"command":"pwd"}), "")
        self.assertEqual(self.dispatch("PostToolUse", tool_name="terminal",
                                       tool_response={"metadata":{"exit_code":0}}), "")
        self.assertEqual(self.dispatch("Stop"), "")
        self.assertEqual(self.dispatch("SessionEnd"), "")
        timeline, = (self.home / "state/runs").glob("*/timeline.jsonl")
        events = [json.loads(line) for line in timeline.read_text(encoding="utf-8").splitlines()]
        terminal = [(e["source"], e["kind"], e["status"]) for e in events if e["name"] == "terminal"]
        self.assertEqual(terminal, [("hook", "call", ""), ("hook", "result", "success")])

    def test_default_raisa_install(self):
        self.install(self.home / ".openhands/plugins/installed/agent-run-review")
        self.check_recording()

    def test_configured_raisa_persistence(self):
        persistence = self.home / "raisa data"
        self.install(persistence / "plugins/installed/agent-run-review")
        self.env["OH_PERSISTENCE_DIR"] = persistence.as_posix()
        self.check_recording()

    def test_explicit_roots(self):
        for variable in ("PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT"):
            with self.subTest(variable=variable):
                self.env[variable] = ROOT.as_posix()
                self.assertEqual(self.dispatch("SessionStart"), "")
                del self.env[variable]
        self.assertTrue((self.home / "state/runs.sqlite3").is_file())

    def test_missing_recorder_does_not_reject_a_tool(self):
        for event in HOOKS:
            with self.subTest(event=event):
                self.assertTrue(self.dispatch(event), "missing recorder should produce a diagnostic")

    def test_broken_storage_does_not_reject_a_tool(self):
        self.env["PLUGIN_ROOT"] = ROOT.as_posix()
        invalid = self.home / "not-a-directory"
        invalid.write_text("fixture", encoding="utf-8")
        self.env["AGENT_RUN_REVIEW_HOME"] = invalid.as_posix()
        self.assertTrue(self.dispatch("PreToolUse", tool_name="terminal"))
