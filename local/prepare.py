"""Prepare Codex duel harnesses in their persistent client workspaces."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import secrets
import subprocess
import tarfile
import time

from provision import CLIENTS, ROOT, client_ids, docker, match_lock, process_running, run, save

PROMPT = """Pick a build and build a harness to pilot that build in a 1v1 duel.

Follow AGENTS.md. Choose an existing supplied build and write next-match.json.
Implement start(context) and tick(observation, memory) in modules/duel/harness.py.
Read existing work and feedback before editing. Prepare the harness only: do not
start gameplay, provision characters, run a duel, or commit or push changes.
Finish with a short explanation of your build and combat strategy.
"""


def run_id():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + secrets.token_hex(3)


def ready(cid):
    if any(process_running(cid, process) for process in ('codex', 'agent-wow')):
        raise ValueError(f'Client {cid[:12]} is busy; finish its current session first')
    docker('exec', '--user', 'node', cid, 'codex', 'login', 'status')


def previous_session(cid):
    # Used only when adopting an existing interactive conversation.
    return docker('exec', '--user', 'node', cid, 'python3', '-c', """
import json
import os
from pathlib import Path
home = Path(os.environ.get('CODEX_HOME', Path.home() / '.codex'))
for p in sorted((home / 'sessions').rglob('*.jsonl'), key=lambda p: p.stat().st_mtime, reverse=True):
    with p.open() as f:
        meta = json.loads(f.readline()).get('payload', {})
    if meta.get('cwd') == '/workspace':
        print(meta['id'])
        break
else: raise SystemExit('No previous workspace conversation')
""").decode().strip()


def snapshot(cid, archive_path=None):
    payload = docker('exec', '--user', 'node', cid, 'tar', '--exclude=__pycache__', '--exclude=node_modules',
                     '--exclude=.git', '--exclude=.venv', '-czf', '-', '-C', '/workspace', 'modules', 'scripts', 'next-match.json')
    if archive_path is not None:
        archive_path.write_bytes(payload)
    # Hash contents rather than tar timestamps; keep compatibility with saved submissions.
    digest = hashlib.sha256()
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        for m in sorted(archive.getmembers(), key=lambda m: m.name):
            if not m.isdir():
                digest.update(m.name.encode() + b'\0' + m.type + b'\0')
                digest.update(archive.extractfile(m).read() if m.isfile() else m.linkname.encode())
                digest.update(b'\0')
    return digest.hexdigest()


def feedback(path):
    path = Path(path)
    result = json.loads((path / 'result.json').read_text())
    names = [p['name'] for p in result['players']]
    if (len(set(names)) != 2 or len(names) != 2 or result.get('error') or result.get('cleanup_errors')
            or result['outcome'] not in ('finished', 'draw') or not (path / 'states.jsonl').is_file()
            or (result['winner'] not in names if result['outcome'] == 'finished' else result['winner'] is not None)):
        raise ValueError(f'Incomplete duel result: {path}')
    return result


def completed_result(path):
    try:
        return feedback(path)
    except (OSError, KeyError, ValueError):
        return None


def deliver(ids, pair, path, target):
    result = feedback(path)
    prompts = {}
    for index, name in enumerate(pair):
        cid = ids[name]
        docker('exec', '--user', 'node', cid, 'mkdir', '-p', target)
        for filename in ('result.json', 'states.jsonl'):
            docker('cp', Path(path) / filename, f'{cid}:{target}/{filename}')
        docker('exec', cid, 'chown', 'node:node', target + '/result.json', target + '/states.jsonl')
        player, opponent = (result['players'][i]['name'] for i in (index, 1 - index))
        outcome = 'drew' if result['winner'] is None else 'won' if player == result['winner'] else 'lost'
        info = dict(client=name, character=player, outcome=outcome, opponent=opponent)
        docker('exec', '-i', '--user', 'node', cid, 'tee', target + '/player.json', data=json.dumps(info).encode())
        prompts[name] = f'You {outcome} the last duel; review the logs in {target}/ and improve your harness for the next round.'
    return prompts


def turns(ids, roster, sessions, prompts, directory):
    """Start all pending turns together. Record their session IDs; cancel siblings on failure."""
    jobs = {}
    with ExitStack() as stack:
        try:
            for name, prompt in prompts.items():
                cfg, cid = roster[name], ids[name]
                ready(cid)
                out = directory / (name + '-' + secrets.token_hex(3))
                out.mkdir(parents=True)
                (out / (name + '.prompt.txt')).write_text(prompt + '\n')
                cmd = ['codex', 'exec', *(['resume'] if name in sessions else []), '--dangerously-bypass-approvals-and-sandbox', '--json']
                if cfg.get('model'):
                    cmd += ['--model', cfg['model']]
                if cfg.get('effort'):
                    cmd += ['-c', 'model_reasoning_effort=' + json.dumps(cfg['effort'])]
                if name in sessions:
                    cmd.append(sessions[name])
                log = out / (name + '.jsonl')
                pid = '/tmp/duel-' + out.name + '.pid'
                p = subprocess.Popen(['docker', 'exec', '--user', 'node', '-w', '/workspace', cid,
                    'setsid', '--wait', 'sh', '-c', 'echo $$ > "$1"; shift; exec "$@"', 'turn', pid, *cmd, prompt],
                    stdin=subprocess.DEVNULL, stdout=stack.enter_context(log.open('w')),
                    stderr=stack.enter_context((out / (name + '.stderr.log')).open('w')))
                jobs[name] = (p, cid, pid, log)
            while jobs:
                for name, (proc, cid, pid, log) in list(jobs.items()):
                    if proc.poll() is None:
                        continue
                    if proc.returncode:
                        raise RuntimeError(f'{name}: preparation failed; see {log.parent}')
                    with log.open() as events:
                        session = next((e['thread_id'] for e in map(json.loads, events) if e.get('type') == 'thread.started'), None)
                    if not session:
                        raise ValueError(f'No Codex session ID in {log}')
                    docker('exec', '--user', 'node', cid, 'rm', '-f', pid)
                    del jobs[name]
                    sessions[name] = session
                    yield name, log.parent
                if jobs:
                    time.sleep(0.2)
        finally:
            for proc, cid, pid, _ in jobs.values():
                if proc.poll() is None:
                    stop = ['docker', 'exec', '--user', 'node', cid, 'sh', '-c',
                            'test ! -s "$1" || /bin/kill "-$2" -- "-$(cat "$1")"', 'turn', pid]
                    subprocess.run([*stop, 'TERM'], capture_output=True)
                    try:
                        proc.wait(10)
                    except subprocess.TimeoutExpired:
                        subprocess.run([*stop, 'KILL'], capture_output=True)
                        proc.kill()
                        proc.wait()
                subprocess.run(['docker', 'exec', '--user', 'node', cid, 'rm', '-f', pid], capture_output=True)


def parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('--model')
    parser.add_argument('--effort', choices=('low', 'medium', 'high'))
    parser.add_argument('--feedback', type=Path)
    parser.add_argument('--check', action='store_true')
    return parser


def prepare_pair(args, check_build=False):
    with match_lock():
        ids = client_ids()
        sessions = {n: previous_session(ids[n]) for n in CLIENTS} if args.feedback else {}
        if args.check:
            if args.feedback:
                feedback(args.feedback)
            for n in CLIENTS:
                ready(ids[n])
            if check_build:
                run(check=True, acquire_lock=False)
            return
        prompts = deliver(ids, CLIENTS, args.feedback, '/workspace/feedback/' + args.feedback.resolve().name) if args.feedback else dict.fromkeys(CLIENTS, PROMPT)
        out = ROOT / 'tmp/local/preparations' / run_id()
        list(turns(ids, dict.fromkeys(CLIENTS, vars(args)), sessions, prompts, out))
        save(out / 'sessions.json', sessions)
        run(check=True, acquire_lock=False)
        print(f'Harnesses ready. Transcripts: {out}')


if __name__ == '__main__':
    prepare_pair(parser(__doc__).parse_args())
