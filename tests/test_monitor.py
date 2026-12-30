"""Exercise the KOSIS failure boundary without sending real requests."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
import yaml

import CancerDataMonitor as monitor


class MonitorTest(unittest.TestCase):
    def setUp(self):
        def mock_method(obj, name):
            p = patch.object(obj, name)
            self.addCleanup(p.stop)
            return p.start()

        self.get = mock_method(requests, "get")
        self.post = mock_method(requests, "post")
        self.sleep = mock_method(monitor.time, "sleep")
        self.compare = mock_method(monitor, "check_period_change")
        self.compare.return_value = False, None
        self.valid = Mock()
        self.valid.json.return_value = {"resultTreeList": [{"name": "암", "prdInfo": "2023"}]}

    def test_connect_timeout_before_any_side_effect(self):
        self.get.side_effect = requests.exceptions.ConnectTimeout()
        with self.assertLogs(monitor.logger, level="WARNING"):
            self.assertEqual(monitor.main(), 75)
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.compare.assert_not_called()
        self.post.assert_not_called()

    def test_recovery_and_notification_once(self):
        self.get.side_effect = [requests.exceptions.ReadTimeout()] * 3 + [self.valid]
        self.compare.return_value = True, "changed"
        with self.assertLogs(monitor.logger):
            self.assertEqual(monitor.main(), 75)
            self.assertEqual(monitor.main(), 0)
        self.compare.assert_called_once_with({"암": "2023"})
        self.post.assert_called_once()

    def test_transient_timeout_then_no_change(self):
        self.get.side_effect = [requests.exceptions.ConnectTimeout(), self.valid]
        with self.assertLogs(monitor.logger):
            self.assertEqual(monitor.main(), 0)
        self.assertEqual(self.get.call_count, 2)
        self.post.assert_not_called()

    def test_empty_response_is_not_a_network_retry(self):
        self.get.return_value.json.return_value = {"resultTreeList": []}
        with self.assertLogs(monitor.logger):
            self.assertEqual(monitor.main(), 1)
        self.compare.assert_not_called()
        self.post.assert_not_called()

    def test_notification_timeout_is_not_a_network_retry(self):
        self.get.return_value = self.valid
        self.compare.return_value = True, "changed"
        self.post.side_effect = requests.exceptions.ConnectTimeout()
        with self.assertLogs(monitor.logger):
            self.assertEqual(monitor.main(), 1)
        self.post.assert_called_once()


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/CancerDataMonitor.yaml"
        cls.jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]

    def check_step(self, job, status):
        steps = self.jobs[job]["steps"]
        script = next(s["run"] for s in steps if s.get("id") == "check")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "outputs"
            output.touch()
            # Simulate the CLI status, but execute the actual workflow shell logic.
            result = subprocess.run(
                ["bash", "-eo", "pipefail", "-c",
                 'python() { return "$MOCK_STATUS"; }\n' + script],
                cwd=tmp, capture_output=True, text=True,
                env=dict(os.environ, GITHUB_JOB=job, GITHUB_OUTPUT=str(output),
                         MOCK_STATUS=str(status)),
            )
            return result.returncode, output.read_text().strip()

    def test_handoff_chain(self):
        for first, second in [("monitor", "retry_monitor"), ("retry_monitor", "last_attempt")]:
            self.assertEqual(self.check_step(first, 75), (0, "retry=true"))
            self.assertEqual(self.jobs[first]["outputs"]["retry"], "${{ steps.check.outputs.retry }}")
            self.assertEqual(self.jobs[second]["needs"], first)
            self.assertEqual(self.jobs[second]["if"], f"needs.{first}.outputs.retry == 'true'")
        self.assertEqual(self.check_step("last_attempt", 75), (75, ""))

    def test_no_replay_after_success_or_other_failure(self):
        for job in ("monitor", "retry_monitor", "last_attempt"):
            self.assertEqual(self.check_step(job, 0), (0, ""))
            self.assertEqual(self.check_step(job, 1), (1, ""))
            push = next(s for s in self.jobs[job]["steps"] if "git push" in s.get("run", ""))
            self.assertEqual(push["if"], "steps.check.outputs.retry != 'true'")
