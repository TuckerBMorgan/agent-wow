"""Run Codex preparation turns in entrant workspaces; snapshot their submissions and return match feedback."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import time

from provision import docker, process_running

PROMPT = """Pick a build and build a harness to pilot that build in a 1v1 duel.

Follow AGENTS.md. Choose an existing supplied build and write next-match.json.
Implement start(context) and tick(observation, memory) in modules/duel/harness.py.
Read existing work and feedback before editing. Prepare the harness only: do not
start gameplay, provision characters, run a duel, or commit or push changes.
Finish with a short explanation of your build and combat strategy.
"""


def ready(cid):
    if any(process_running(cid, process) for process in ('codex', 'agent-wow')):
        raise ValueError(f'Client {cid[:12]} is busy; finish its current session first')
    docker('exec', '--user', 'node', cid, 'codex', 'login', 'status')


def snapshot(cid, archive_path=None):
    # Sorted names and a fixed timestamp make the archive bytes depend only on the submitted files.
    payload = docker('exec', '--user', 'node', cid, 'tar', '--sort=name', '--mtime=@0', '--exclude=__pycache__', '--exclude=node_modules',
                     '--exclude=.git', '--exclude=.venv', '-czf', '-', '-C', '/workspace', 'modules', 'scripts', 'next-match.json')
    if archive_path is not None:
        archive_path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def feedback(path):
    result = json.loads((Path(path) / 'result.json').read_text())
    if result['outcome'] == 'error' or result.get('error') or result.get('cleanup_errors'):
        raise ValueError(f'Incomplete duel result: {path}')
    return result


def completed_result(path):
    try:
        return feedback(path)
    except (OSError, KeyError, ValueError):
        return None


def deliver(ids, pair, path, target):
    result = feedback(path)
    for index, name in enumerate(pair):
        player, opponent = (result['players'][i]['name'] for i in (index, 1 - index))
        outcome = 'drew' if result['winner'] is None else 'won' if player == result['winner'] else 'lost'
        files = {f: (Path(path) / f).read_bytes() for f in ('result.json', 'states.jsonl')}
        files['player.json'] = json.dumps(dict(client=name, character=player, outcome=outcome, opponent=opponent)).encode()
        for filename, body in files.items():  # Written as node, so the agent owns its feedback.
            docker('exec', '-i', '--user', 'node', ids[name], 'sh', '-c', 'mkdir -p "$1" && cat > "$1/$2"', 'sh', target, filename, data=body)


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
