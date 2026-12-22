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
cmd = ['uvx', '--python', '3.12', '--from', 'detect-secrets==1.5.0', 'detect-secrets', '-c', '1', 'scan', '--no-verify', '--exclude-files', exclude]

def git(*args):
    return subprocess.check_output(['git', *args])

def paths(data):
    return [os.fsdecode(p) for p in data.split(b'\0') if p and not re.search(exclude, os.fsdecode(p))]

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

workspace = paths(git('ls-files', '-c', '-z') + git('ls-files', '-o', '--exclude-standard', '-z'))
workspace = sorted({p for p in workspace if (root / p).is_file()})
check(root, workspace, (root / '.secrets.baseline').read_bytes())
staged = paths(git('diff', '--cached', '--name-only', '--diff-filter=ACMRT', '-z'))
if staged:
    baseline = git('show', ':.secrets.baseline')
    with tempfile.TemporaryDirectory() as tmp:
        for path in staged:
            target = pathlib.Path(tmp, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(git('show', ':' + path))
        check(tmp, staged, baseline)
PY
