from pathlib import Path
import subprocess
from django.test import SimpleTestCase


class LocationFeedbackTests(SimpleTestCase):
    def test_success_failure_retry_and_late_callbacks(self):
        run = subprocess.run(["node", str(Path(__file__).with_name("location_feedback_check.cjs"))],
                             capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
