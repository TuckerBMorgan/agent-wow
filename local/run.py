#!/usr/bin/env python3
"""Local realm + two clients. First start:
python3 local/run.py up

Open either workspace: python3 local/run.py exec --user node client-1 bash
Inside it, run codex and sign in with your subscription account.
After both agents select builds and write harnesses, exit Codex and run local/duel.py.
Inspect: python3 local/run.py ps; stop: python3 local/run.py down
Workspaces and logins persist until their Docker volumes are removed.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / 'tmp/local'
CATALOG = 'd199b79cbe6ae1627410df841a3aa1d06ccd3611ebbc7eaae34bba8ea291c19b'  # sha256 of the character catalog archive.
WORKSPACE = '02c60989141dc6027784a2920386bfd39c111e4a'  # Revision of the agents' duel workspace.
BUILDS, CLONE = STATE / 'builds' / CATALOG, STATE / 'duel-workspace'


def run(*command, **options):
    return subprocess.run([str(part) for part in command], check=True, **options)


os.environ['DUEL_BUILDS'] = str(BUILDS)
compose = ['docker', 'compose', '--project-name', 'agent-wow-local', '--project-directory', str(ROOT),
           '-f', str(ROOT / 'runtime/compose.yaml'), '-f', str(ROOT / 'local/compose.yaml')]
if sys.argv[1:] not in ([], ['up']):
    os.execvp('docker', compose + sys.argv[1:])
BUILDS.parent.mkdir(parents=True, exist_ok=True)
if not BUILDS.exists():
    run('aws', 's3api', 'get-object', '--region', 'us-west-2', '--bucket', 'agent-wow-duel-builds-7edcf3cd7078',
        '--key', 'catalog/builds-v1.tar.gz', '--version-id', '80r43x7UAohIm1p.p0BH1SlQh76XycbR',
        STATE / 'builds.tar.gz', stdout=subprocess.DEVNULL)
    if hashlib.sha256((STATE / 'builds.tar.gz').read_bytes()).hexdigest() != CATALOG:
        raise SystemExit('Character catalog checksum does not match the pinned version')
    shutil.unpack_archive(STATE / 'builds.tar.gz', STATE / 'unpacked')
    (STATE / 'unpacked/builds').rename(BUILDS)
if subprocess.run(['git', '-C', str(CLONE), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip() != WORKSPACE:
    run('git', 'init', '--quiet', CLONE)
    run('git', '-C', CLONE, 'fetch', '--depth', '1', 'https://github.com/TuckerBMorgan/agent-wow-workspace-1v1-arena.git', WORKSPACE)
    run('git', '-C', CLONE, 'checkout', '--quiet', '-B', 'main', 'FETCH_HEAD')
run('docker', 'build', '-t', 'agent-wow-workspace:local', '--build-arg', 'WORKSPACE_REF=4d50bd316ae2498314f9ee5f4edcdaad7b06c216',
    '-f', ROOT / 'runtime/Dockerfile', ROOT)
run(*compose, 'up', '--detach', '--build', '--wait', '--wait-timeout', '1800')
