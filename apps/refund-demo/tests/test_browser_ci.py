"""Exercise the real offline and mocked-provider browser flow in hosted CI.

The standalone check.sh remains the local full browser entry point. Hosted CI
already calls policy_gate.py; use that runner's installed browser, without
changing any deployment or workflow configuration.
"""
import os
from pathlib import Path
import shutil
import subprocess
import unittest


class HostedBrowserAcceptance(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("GITHUB_ACTIONS") == "true",
                         "Hosted browser verification runs in GitHub Actions; locally use check.sh")
    def test_hosted_browser_offline_and_mocked_provider(self):
        root = Path(__file__).resolve().parent.parent
        self.assertIsNotNone(shutil.which("node"), "Node must be available on the hosted runner")
        chrome = os.environ.get("CHROME_BIN") or shutil.which("google-chrome") or shutil.which("chromium")
        self.assertIsNotNone(chrome, "Hosted runner must provide Chrome or Chromium")
        env = {**os.environ, "CHROME_BIN": chrome, "PYTHON": shutil.which("python3") or "python3"}
        subprocess.run(["node", "tests/browser.mjs"], cwd=root, env=env, check=True, timeout=180)
