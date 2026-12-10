"""Black-box tests of the installed plugin CLI using a temporary state directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "skills/agent-run-review/scripts/review.py"


class RunReviewTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = dict(os.environ, AGENT_RUN_REVIEW_HOME=temp.name, OPENHANDS_SESSION_ID="test-session",
                        AGENT_RUN_REVIEW_AUTO_SYNC="0", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")

    def cli(self, *args, data=None, check=True):
        return subprocess.run([sys.executable, "-X", "utf8", str(CLI), *args], env=self.env,
                              input=json.dumps(data) if data is not None else None,
                              capture_output=True, text=True, encoding="utf-8", check=check)

    def report(self, run):
        path = Path(self.cli("report", "--run", run).stdout.strip())
        return json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))

    def hook(self, event, tool=None, result=None):
        self.cli("hook", data={"event_type": event, "session_id": "test-session",
                               "tool_name": tool, "tool_response": result})

    def test_retries_gates_and_nested_hardware_scopes(self):
        run = self.cli("start", "--expected", "operator-adapt", "--version", "0.8.2-next",
                       "--model-type", "vlm").stdout.strip()
        self.cli("step", "2.0b", "pass", "--attempt", "1")
        self.cli("step", "2.2", "pass", "--attempt", "1")
        self.cli("step", "2.1a", "pass", "--attempt", "1", "--side", "nv",
                 "--image-smoke", "--evidence", "image-response-12")
        for state in ("fail", "human"):
            self.cli("step", "2.1a", state, "--attempt", "1", "--side", "tsm", "--issue", "decoder")
        self.cli("step", "2.1a", "pass", "--attempt", "2", "--side", "tsm",
                 "--image-smoke", "--evidence", "image-response-29")
        self.cli("step", "2.4", "start", "--attempt", "1", "--side", "tsm")
        r = self.report(run)
        self.assertEqual(r["attempt_metrics"]["retries"], 1)
        self.assertEqual(r["attempt_metrics"]["human_interventions"], 1)
        self.assertEqual([c["status"] for c in r["prerequisites"]], ["met"] * 3)
        self.cli("rollup")
        group = json.loads((self.home / "rollup.json").read_text(encoding="utf-8"))[0]
        self.assertEqual(group["issues"]["2.1a / decoder"]["occurrences"], 1)
        new_run = self.cli("start", "--new").stdout.strip()
        self.assertNotEqual(new_run, run)
        self.assertEqual(self.report(new_run)["steps"], [])
        self.cli("start", "--cid", "second-session", "--resume", run)
        self.assertEqual(len(self.report(run)["coverage"]), 2)

    def test_hook_lifecycle_and_incomplete_result(self):
        self.hook("SessionStart")
        for result in ({"metadata":{"exit_code":0}}, {"metadata":{"exit_code":1}}, None):
            self.hook("PreToolUse", "terminal")
            if result is not None:
                self.hook("PostToolUse", "terminal", result)
        self.hook("Stop")
        summary = next((self.home / "runs").glob("*/summary.json"))
        r = json.loads(summary.read_text(encoding="utf-8"))
        self.assertEqual(r["tools"]["terminal"], dict(success=1, failed=1, rejected=0,
                                                     unknown=1, success_pct=50.0))
        self.assertEqual(r["expected_skill_evidence"], "unknown")

    def test_paginated_stop_scrubs_and_replays_once(self):
        def event(i, kind, **fields):
            return dict(id=f"e{i}", kind=kind, timestamp=f"2020-01-01T00:00:0{i}Z", **fields)
        first = [event(1, "MessageEvent", activated_skills=["operator-adapt"], llm_message="PRIVATE-PROMPT"),
                 event(2, "ActionEvent", tool_name="terminal", tool_call_id="c1",
                       action={"command":"echo PRIVATE-COMMAND"})]
        second = [event(3, "ObservationEvent", tool_name="terminal", tool_call_id="c1",
                        observation={"metadata":{"exit_code":0}, "content":"PRIVATE-OUTPUT"})]
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append(urlsplit(self.path))
                more = parse_qs(calls[-1].query).get("page_id") == ["next"]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"items": second if more else first,
                                             "next_page_id": None if more else "next"}).encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.env.update(AGENT_RUN_REVIEW_SERVER=f"http://127.0.0.1:{server.server_port}",
                            AGENT_RUN_REVIEW_AUTO_SYNC="1")
            run = self.cli("start", "--expected", "operator-adapt").stdout.strip()
            self.hook("Stop")
            self.hook("Stop")
            self.assertEqual(len(calls), 4)
            self.assertTrue(all(c.path == "/api/conversations/test-session/events/search" for c in calls))
            r = self.report(run)
            self.assertEqual(r["expected_skill_evidence"], "observed")
            self.assertEqual(r["tools"]["terminal"]["success"], 1)
            timeline = (self.home / "runs" / run / "timeline.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE", timeline)
            self.assertNotIn(b"PRIVATE", (self.home / "runs.sqlite3").read_bytes())
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
