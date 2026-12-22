#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
python3 - <<'PY'
import json
import os
import pathlib
import re
import subprocess
import tempfile

root = pathlib.Path.cwd()
exclude = r'^(\.git|\.pytest_cache|\.venv|\.venv-test|__pycache__|logs|models|_gate-[a-z0-9.-]+-src)/|^\.secrets\.baseline$'
cmd = ['uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify', '--exclude-files', r'^\.secrets\.baseline$']

def git(*args):
    return subprocess.check_output(['git', *args])

def paths(data, pattern=r'^\.secrets\.baseline$'):
    return [os.fsdecode(p) for p in data.split(b'\0') if p and not re.search(pattern, os.fsdecode(p))]

def check(directory, files, baseline):
    if not files:
        return
    result = json.loads(subprocess.check_output(cmd + ['--', *files], cwd=directory))['results']
    known = json.loads(baseline)['results']
    for path, entries in result.items():
        allowed = {(x['type'], x['hashed_secret']) for x in known.get(path, [])}
        for entry in entries:
            if (entry['type'], entry['hashed_secret']) not in allowed:
                print(f"新疑似密钥: {path}:{entry['line_number']} ({entry['type']})", flush=True)
                raise SystemExit(1)

tracked = paths(git('ls-files', '-c', '-z'))
untracked = paths(git('ls-files', '-o', '--exclude-standard', '-z'), exclude)
workspace = sorted({p for p in tracked + untracked if (root / p).is_file()})
check(root, workspace, (root / '.secrets.baseline').read_bytes())
staged = paths(git('diff', '--cached', '--name-only', '--diff-filter=ACMRT', '-z'))
if staged:
    baseline = git('show', ':.secrets.baseline')
    with tempfile.TemporaryDirectory() as tmp:
        git('checkout-index', '-a', '-f', '--prefix=' + tmp + '/')
        files = [p for p in tracked if (pathlib.Path(tmp) / p).is_file()]
        check(tmp, files, baseline)
PY
