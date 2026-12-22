#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
python3 - <<'PY'
import json
import os
import pathlib
import re
import subprocess
import sys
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

index_entries = []
for entry in git('ls-files', '-s', '-z').split(b'\0'):
    if not entry:
        continue
    metadata, raw_path = entry.split(b'\t', 1)
    mode, oid, stage = metadata.split()
    if stage != b'0':
        print(f"索引冲突: {os.fsdecode(raw_path)} (stage {os.fsdecode(stage)})", file=sys.stderr, flush=True)
        raise SystemExit(1)
    index_entries.append((mode, oid, raw_path))

tracked = paths(git('ls-files', '-c', '-z'))
untracked = paths(git('ls-files', '-o', '--exclude-standard', '-z'), exclude)
workspace = sorted({p for p in tracked + untracked if (root / p).is_file()})
check(root, workspace, (root / '.secrets.baseline').read_bytes())
baseline = git('cat-file', 'blob', ':.secrets.baseline')
with tempfile.TemporaryDirectory() as tmp:
    files = []
    for mode, oid, raw_path in index_entries:
        if mode not in (b'100644', b'100755', b'120000'):
            continue
        path = os.fsdecode(raw_path)
        if re.search(r'^\.secrets\.baseline$', path):
            continue
        destination = pathlib.Path(tmp) / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(git('cat-file', 'blob', os.fsdecode(oid)))
        files.append(path)
    check(tmp, files, baseline)
PY
