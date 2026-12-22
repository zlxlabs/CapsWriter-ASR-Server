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
                     'scripts/secret_scan.sh', 'config_server.py', 'requirements-server.txt',
                     '.gitignore', 'THREAT-MODEL.md', '.gate/security-review-paths'):
            self.assertTrue(any(fnmatch.fnmatchcase(path, p) for p in patterns), path)
        for path in ('docs/README.md', 'tests/test_health.py', 'examples/websocket_transcribe.py', 'models/FireRed.ipynb'):
            self.assertFalse(any(fnmatch.fnmatchcase(path, p) for p in patterns), path)

    def test_scan_command(self):
        text = (ROOT / 'scripts/secret_scan.sh').read_text()
        for value in ('detect-secrets==1.5.0', '--no-verify', "'ls-files'", "'-s'", "'cat-file'", "':.secrets.baseline'", "'--exclude-standard'", "'--'", "stage != b'0'"):
            self.assertIn(value, text)
        self.assertNotIn('checkout-index', text)


@unittest.skipUnless(os.environ.get('RUN_SECRET_SCAN_TEST') == '1', '需要显式启用真实扫描')
class ScanTests(unittest.TestCase):
    def test_real_repository_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            def run(*args, check=True):
                return subprocess.run(args, cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)
            run('git', 'init', '-q')
            run('git', 'config', 'user.email', 'test@example.invalid')
            run('git', 'config', 'user.name', 'Test')
            (repo / 'scripts').mkdir()
            shutil.copy(ROOT / 'scripts/secret_scan.sh', repo / 'scripts/secret_scan.sh')
            run('uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify')
            baseline = run('uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify').stdout
            (repo / '.secrets.baseline').write_bytes(baseline)
            (repo / '.gitignore').write_text('ignored.txt\n')
            (repo / 'tracked.txt').write_text('safe\n')
            run('git', 'add', '.')
            run('git', 'commit', '-qm', 'base')
            def scan():
                return run('bash', 'scripts/secret_scan.sh', check=False).returncode
            secret = 'AWS_ACCESS_KEY_ID = ' + 'AKIA' + 'IOSFODNN7EXAMPLE' + '\n'
            self.assertEqual(scan(), 0)
            (repo / 'models').mkdir()
            (repo / 'models' / 'leak.txt').write_text('safe\n')
            run('git', 'add', 'models/leak.txt')
            run('git', 'commit', '-qm', 'tracked model')
            (repo / 'models' / 'leak.txt').write_text(secret)
            self.assertNotEqual(scan(), 0)
            (repo / 'models' / 'leak.txt').write_text('safe\n')
            (repo / 'ignored.txt').write_text(secret)
            self.assertEqual(scan(), 0)
            (repo / 'tracked.txt').write_text(secret)
            self.assertNotEqual(scan(), 0)
            (repo / 'tracked.txt').write_text('safe\n')
            (repo / 'new.txt').write_text(secret)
            self.assertNotEqual(scan(), 0)
            (repo / 'new.txt').unlink()
            (repo / 'sub' / 'models').mkdir(parents=True)
            (repo / 'sub' / 'models' / 'x.txt').write_text(secret)
            self.assertNotEqual(scan(), 0)
            (repo / 'sub' / 'models' / 'x.txt').unlink()
            skipped = repo / 'skip-worktree.txt'
            skipped.write_text(secret)
            run('git', 'add', 'skip-worktree.txt')
            run('git', 'commit', '-qm', 'skip-worktree fixture')
            run('git', 'update-index', '--skip-worktree', 'skip-worktree.txt')
            skipped.write_text('safe\n')
            self.assertEqual(run('git', 'diff', '--cached', '--quiet', check=False).returncode, 0)
            self.assertNotEqual(scan(), 0)
            run('git', 'update-index', '--no-skip-worktree', 'skip-worktree.txt')
            run('git', 'rm', '-q', '-f', 'skip-worktree.txt')
            run('git', 'commit', '-qm', 'remove skip-worktree fixture')
            self.assertEqual(scan(), 0)
            link = repo / 'secret-link'
            link.symlink_to(secret.strip())
            run('git', 'add', 'secret-link')
            link.unlink()
            link.write_text('safe\n')
            self.assertNotEqual(scan(), 0)
            run('git', 'rm', '-q', '-f', 'secret-link')
            self.assertEqual(scan(), 0)
            (repo / 'tracked.txt').write_text(secret)
            run('git', 'add', 'tracked.txt')
            (repo / 'tracked.txt').write_text('safe\n')
            self.assertNotEqual(scan(), 0)
            (repo / 'tracked.txt').write_text(secret)
            updated = run('uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify', 'tracked.txt').stdout
            (repo / '.secrets.baseline').write_bytes(updated)
            self.assertNotEqual(scan(), 0)
            run('git', 'add', '.secrets.baseline')
            self.assertEqual(scan(), 0)
            (repo / 'tracked.txt').write_text(secret + 'AWS_ACCESS_KEY_ID = ' + 'AKIA' + 'I44QH8DHBEXAMPLE' + '\n')
            self.assertNotEqual(scan(), 0)

            run('git', 'reset', '--hard', '-q', 'HEAD')
            run('git', 'switch', '-qc', 'ours')
            (repo / 'tracked.txt').write_text(secret)
            run('git', 'add', 'tracked.txt')
            run('git', 'commit', '-qm', 'ours contains fixture secret')
            run('git', 'switch', '-qc', 'theirs', 'HEAD~1')
            (repo / 'tracked.txt').write_text('theirs safe content\n')
            run('git', 'add', 'tracked.txt')
            run('git', 'commit', '-qm', 'theirs safe content')
            merge = run('git', 'merge', '--no-edit', 'ours', check=False)
            self.assertNotEqual(merge.returncode, 0)
            unmerged = run('git', 'ls-files', '-u', '--', 'tracked.txt').stdout
            for stage in (b'1', b'2', b'3'):
                self.assertIn(b' ' + stage + b'\ttracked.txt', unmerged)
            (repo / 'tracked.txt').write_text('safe\n')
            conflict = run('bash', 'scripts/secret_scan.sh', check=False)
            self.assertNotEqual(conflict.returncode, 0)
            output = (conflict.stdout + conflict.stderr).decode(errors='replace')
            self.assertRegex(conflict.stderr.decode(errors='replace'), r'tracked\.txt.*stage [123]')
            self.assertNotIn(secret.strip(), output)
            self.assertNotIn('AKIA' + 'IOSFODNN7EXAMPLE', output)


if __name__ == '__main__':
    unittest.main()
