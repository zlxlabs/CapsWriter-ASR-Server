import fnmatch
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ContractTests(unittest.TestCase):
    def test_threat_model(self):
        data = (ROOT / 'THREAT-MODEL.md').read_bytes()
        text = data.decode('utf-8')
        self.assertLessEqual(len(data), 2048)
        for word in ('WebSocket', 'HTTP', 'proxy', 'SDK', '信任', '密钥'):
            self.assertIn(word, text)

    def test_review_partition(self):
        patterns = (ROOT / '.gate/security-review-paths').read_text().splitlines()
        for path in ('core/server/app.py', 'sdk/capswriter_asr/client.py', 'deploy/update.sh',
                     'config_server.py', 'requirements-server.txt',
                     '.gitignore', 'THREAT-MODEL.md', '.gate/security-review-paths'):
            self.assertTrue(any(fnmatch.fnmatchcase(path, p) for p in patterns), path)
        for path in ('docs/README.md', 'tests/test_health.py', 'examples/websocket_transcribe.py', 'models/FireRed.ipynb'):
            self.assertFalse(any(fnmatch.fnmatchcase(path, p) for p in patterns), path)


    def test_centralized_gate_v2_secret_scan_contract(self):
        """Secret scanning is enforced centrally by zlxlabs/gate@v2 preflight on PRs."""
        import json as _json
        import re as _re

        gate_lines = [
            line.split("#", 1)[0].rstrip()
            for line in (ROOT / ".github" / "workflows" / "gate.yml").read_text(encoding="utf-8").splitlines()
        ]
        self.assertTrue(any(_re.match(r"^\s+pull_request\s*:", l) for l in gate_lines))
        self.assertTrue(any(
            _re.match(r"^\s+uses:\s*zlxlabs/gate/\.github/workflows/gate-v2\.yml@v2\s*$", l)
            for l in gate_lines
        ))
        baseline_raw = (ROOT / ".secrets.baseline").read_bytes()
        self.assertGreater(len(baseline_raw), 0)
        self.assertLess(len(baseline_raw), 1024 * 1024)
        self.assertTrue(baseline_raw.endswith(b"\n"))
        baseline = _json.loads(baseline_raw.decode("utf-8"))
        self.assertIsInstance(baseline.get("results"), dict)
        self.assertIsInstance(baseline.get("plugins_used"), list)
        self.assertGreater(len(baseline["plugins_used"]), 0)
        self.assertIsInstance(baseline.get("filters_used"), list)
        self.assertGreater(len(baseline["filters_used"]), 0)


if __name__ == "__main__":
    unittest.main()
