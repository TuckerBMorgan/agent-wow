#!/usr/bin/env python3
"""Run rounds of duels between agents: each prepares a harness with Codex, every pair duels, and the results go back.

Run python3 local/tournament.py [--rounds 100] [--seconds 180] [--roster FILE | --base | --resume FOLDER].
State, logs and results: tmp/local/tournaments/.
"""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import fcntl
import hashlib
from itertools import combinations
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

import duel
from duel import docker

PROMPT = """Pick a build and build a harness to pilot that build in a 1v1 duel.

Follow AGENTS.md. Choose an existing supplied build and write next-match.json.
Implement start(context) and tick(observation, memory) in modules/duel/harness.py.
Read existing work and feedback before editing. Prepare the harness only: do not
start gameplay, provision characters, run a duel, or commit or push changes.
Finish with a short explanation of your build and combat strategy.
"""


def save(path, value):
    """Write a JSON file in one step, so that a reader never sees half of it."""
    path.with_suffix('.tmp').write_text(json.dumps(value, indent=2) + '\n')
    path.with_suffix('.tmp').replace(path)


def scores(names, matches):
    """Each entrant's wins, losses, draws and points (a win 1, a draw 0.5) over the finished matches."""
    table = {n: dict(wins=0, losses=0, draws=0, points=0) for n in names}
    for m in matches:
        if m['status'] == 'finished':
            for n in m['entrants']:
                outcome = 'draws' if m['winner'] is None else 'wins' if n == m['winner'] else 'losses'
                table[n][outcome] += 1
                table[n]['points'] += {'wins': 1, 'draws': 0.5, 'losses': 0}[outcome]
    return table


def entrants(state, data):
    """Each entrant's container. A roster tournament first starts one client per entrant."""
    base = duel.containers(*duel.CLIENTS)
    if data['base_clients']:
        return base
    config = state / 'compose.json'
    if not config.exists():  # A copy of client-1 per entrant, with volumes of its own, on the realm's network.
        realm = json.loads(subprocess.run([sys.executable, Path(__file__).with_name('run.py'), 'config', '--format', 'json'],
                                          check=True, capture_output=True).stdout)
        client = realm['services']['client-1']
        shared = {key: client[key] for key in ('image', 'privileged', 'tmpfs', 'healthcheck', 'networks')}
        builds = [volume for volume in client['volumes'] if volume['target'] == '/workspace/builds']
        services, volumes = {}, {}
        for name in data['entrants']:
            mounts = {name + '-workspace': '/workspace', name + '-home': '/home/node', name + '-docker': '/var/lib/docker'}
            volumes.update(dict.fromkeys(mounts, {}))
            services[name] = dict(shared, volumes=[f'{volume}:{target}' for volume, target in mounts.items()] + builds)
        network = dict(external=True, name=realm['networks']['game']['name'])
        save(config, dict(services=services, volumes=volumes, networks={'game': network}))
    subprocess.run(['docker', 'compose', '-p', data['project'], '-f', config, 'up', '--detach', '--wait',
                    '--wait-timeout', '240', '--no-recreate', '--pull', 'never'], check=True)
    ids = duel.containers(*data['entrants'], project=data['project'])
    auth = docker('exec', '--user', 'node', base['client-1'], 'cat', '/home/node/.codex/auth.json').encode()
    for cid in ids.values():  # client-1's Codex login, for an entrant that has none yet.
        docker('exec', '-i', '--user', 'node', cid, 'sh', '-ec',
               'umask 077; mkdir -p ~/.codex; test -s ~/.codex/auth.json || cat > ~/.codex/auth.json', data=auth)
    return ids


def snapshot(cid, archive=None):
    """The checksum of an entrant's submission: its modules, scripts and build selection. Keeps the archive if asked."""
    # Sorted names and a fixed timestamp make the archive bytes depend only on the submitted files.
    payload = subprocess.run(['docker', 'exec', '--user', 'node', cid, 'tar', '--sort=name', '--mtime=@0',
                              '--exclude=__pycache__', '--exclude=node_modules', '--exclude=.git', '--exclude=.venv', '-czf', '-',
                              '-C', '/workspace', 'modules', 'scripts', 'next-match.json'], check=True, capture_output=True).stdout
    if archive:
        archive.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def result(path):
    """A match's result, or None unless its duel ran to a win or a draw."""
    try:
        result = json.loads((Path(path) / 'result.json').read_text())
    except (OSError, ValueError):
        return None
    return None if result['outcome'] == 'error' else result


def deliver(ids, pair, path, target):
    """Copy a match's result and state log into both entrants' workspaces, each with a note on how that entrant did."""
    fought = result(path)
    for index, name in enumerate(pair):
        player, opponent = (fought['players'][i]['name'] for i in (index, 1 - index))
        outcome = 'drew' if fought['winner'] is None else 'won' if player == fought['winner'] else 'lost'
        files = {f: (Path(path) / f).read_bytes() for f in ('result.json', 'states.jsonl')}
        files['player.json'] = json.dumps(dict(client=name, character=player, outcome=outcome, opponent=opponent)).encode()
        for filename, body in files.items():  # Written as node, so the agent owns its feedback.
            docker('exec', '-i', '--user', 'node', ids[name], 'sh', '-c', 'mkdir -p "$1" && cat > "$1/$2"', 'sh', target, filename,
                   data=body)


def turns(ids, roster, sessions, prompts, directory):
    """Run a Codex turn in each prompted entrant, all at once. Yields each as it finishes; a failure stops the rest."""
    jobs = {}
    with ExitStack() as stack:
        try:
            for name, prompt in prompts.items():
                cfg, cid = roster[name], ids[name]
                if duel.codex(cid) or docker('exec', cid, 'pgrep', '-x', 'agent-wow', check=False):
                    raise ValueError(name + ' is busy; finish its current session first')
                docker('exec', '--user', 'node', cid, 'codex', 'login', 'status')
                out = directory / (name + '-' + secrets.token_hex(3))
                out.mkdir(parents=True)
                (out / (name + '.prompt.txt')).write_text(prompt + '\n')
                later = name in sessions  # Later turns resume the entrant's conversation.
                cmd = ['codex', 'exec', *['resume'][:later], '--dangerously-bypass-approvals-and-sandbox', '--json',
                       *(['--model', cfg['model']] if cfg.get('model') else []),
                       *(['-c', 'model_reasoning_effort=' + json.dumps(cfg['effort'])] if cfg.get('effort') else []),
                       *([sessions[name]] if later else [])]
                log, pid = out / (name + '.jsonl'), '/tmp/duel-' + out.name + '.pid'
                # setsid gives the turn its own process group, recorded in the pid file, so that all of it can be stopped.
                process = subprocess.Popen(['docker', 'exec', '--user', 'node', '-w', '/workspace', cid, 'setsid', '--wait',
                                            'sh', '-c', 'echo $$ > "$1"; shift; exec "$@"', 'turn', pid, *cmd, prompt],
                                           stdin=subprocess.DEVNULL, stdout=stack.enter_context(log.open('w')),
                                           stderr=stack.enter_context((out / (name + '.stderr.log')).open('w')))
                jobs[name] = (process, cid, pid, log)
            while jobs:
                for name, (process, cid, pid, log) in list(jobs.items()):
                    if process.poll() is None:
                        continue
                    if process.returncode:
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
            for process, cid, pid, _ in jobs.values():  # Turns still running after a failure or an interrupt.
                stop = ('exec', '--user', 'node', cid, 'sh', '-c', 'test ! -s "$1" || /bin/kill "-$2" -- "-$(cat "$1")"', 'sh', pid)
                if process.poll() is None:
                    docker(*stop, 'TERM', check=False)
                    try:
                        process.wait(10)
                    except subprocess.TimeoutExpired:
                        docker(*stop, 'KILL', check=False)
                        process.kill()
                        process.wait()
                docker('exec', '--user', 'node', cid, 'rm', '-f', pid, check=False)


def play_match(directory, data, rd, ids, pair):
    """Duel one pair, unless this round already has their result."""
    match = next((m for m in reversed(rd['matches']) if set(m['entrants']) == set(pair)), None)
    if match and match['status'] == 'finished':
        return
    fought = None
    if match and match['status'] == 'dueling':  # Interrupted: count the fight if it had written its result.
        fought = result(match['path'])
        if fought is None:
            match['status'] = 'error'
    if fought is None:
        for n in pair:
            if snapshot(ids[n]) != rd['submissions'][n]['sha256']:
                raise RuntimeError(f'{n}: submission changed during the round')
        path = directory / 'matches' / ('-vs-'.join(pair) + '-' + secrets.token_hex(3))
        match = dict(entrants=list(pair), status='dueling', path=str(path))
        rd['matches'].append(match)
        save(directory.parent / 'summary.json', data)
        try:
            duel.duel(data['seconds'], False, {n: ids[n] for n in pair}, path, wait=True)
        except Exception as exc:
            match.update(status='error', error=str(exc))
            raise
        fought = result(path)
    fighters = {p['name']: n for p, n in zip(fought['players'], match['entrants'])}
    match.update(status='finished', winner=fighters.get(fought['winner']), outcome=fought['outcome'])


def play(state, data, ids):
    """Every round still to do: prepare all entrants, duel every pair, then hand each entrant its results."""
    checkpoint = state / 'summary.json'
    roster, rounds = data['entrants'], data['rounds']
    for i in range(data['rounds_requested']):
        if i == len(rounds):
            rounds.append(dict(number=i + 1, status='preparing', matches=[], submissions={}))
        rd = rounds[i]
        if rd['status'] == 'finished':
            continue
        directory = state / f'round-{i + 1:04d}'
        directory.mkdir(exist_ok=True)
        data['status'] = rd['status'] = 'preparing'
        save(checkpoint, data)
        prompts = dict.fromkeys(roster, PROMPT)
        if i:
            last = rounds[i - 1]
            prompt = ('You won {wins}, lost {losses}, and drew {draws} duels last round; '
                      f'review the logs in {last["feedback"]}/ and improve your harness for the next round.')
            prompts = {n: prompt.format(**last['results'][n]) for n in roster}
        pending = {n: prompts[n] for n in roster if n not in rd['submissions']}  # A resumed round keeps its submissions.
        with closing(turns(ids, roster, data['sessions'], pending, directory / 'preparations')) as finished:
            for n, out in finished:
                save(checkpoint, data)
                duel.duel(0, True, {n: ids[n]}, wait=True)  # The build selection must be valid.
                archive = directory / (n + '-submission.tar.gz')
                rd['submissions'][n] = dict(sha256=snapshot(ids[n], archive), archive=str(archive), preparation=str(out))
                save(checkpoint, data)
        target = f'/workspace/feedback/{state.name}/round-{i + 1:04d}'
        pairs = list(combinations(roster, 2))
        offset = i % len(pairs)
        data['status'] = rd['status'] = 'dueling'
        for pair in pairs[offset:] + pairs[:offset]:  # The order rotates and the challenger alternates between rounds.
            play_match(directory, data, rd, ids, pair[::-1] if i % 2 else pair)
            data['standings'] = scores(roster, (m for r in rounds for m in r['matches']))
            save(checkpoint, data)
        for m in rd['matches']:
            if m['status'] == 'finished':
                deliver(ids, m['entrants'], m['path'], target + '/' + '-vs-'.join(m['entrants']))
        rd.update(status='finished', feedback=target, results=scores(roster, rd['matches']))
        save(checkpoint, data)
        print(f'Round {i + 1} finished: {data["standings"]}', flush=True)


def run(args, roster):
    """Start a tournament, or resume one from its summary.json."""
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + secrets.token_hex(3)
    state = args.resume.resolve() if args.resume else duel.STATE / 'tournaments' / stamp
    checkpoint = state / 'summary.json'
    if args.resume and not checkpoint.is_file():
        raise ValueError(f'Missing tournament checkpoint: {checkpoint}')
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # One runner per tournament.
        data = json.loads(checkpoint.read_text()) if args.resume else dict(
            run_id=state.name, project='agent-wow-tournament-' + state.name.lower(), entrants=roster, base_clients=args.base,
            rounds_requested=args.rounds, seconds=args.seconds, rounds=[],
            sessions=dict.fromkeys(roster, '--last') if args.base else {})  # --last continues a client's latest conversation.
        if data.get('status') == 'finished':
            return
        data.pop('error', None)
        data['status'] = 'setting_up'
        save(checkpoint, data)
        print(f'Tournament: {state}', flush=True)
        try:
            play(state, data, entrants(state, data))
            data['status'] = 'finished'
        except BaseException as exc:
            data.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed', error=str(exc))
            raise
        finally:
            save(checkpoint, data)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--roster', type=Path, default=Path(__file__).with_name('roster.json'))
    parser.add_argument('--rounds', type=int, default=100)
    parser.add_argument('--seconds', type=int, default=180)
    parser.add_argument('--resume', type=Path)
    parser.add_argument('--base', action='store_true', help='Continue client-1 and client-2 instead of creating the roster entrants')
    args = parser.parse_args()
    roster = {} if args.resume else dict.fromkeys(duel.CLIENTS, {}) if args.base else json.loads(args.roster.read_text())
    if not args.resume and (not isinstance(roster, dict) or len(roster) < 2 or args.rounds < 1 or args.seconds < 1):
        parser.error('Need a roster of at least two entrants, one round, and a positive duel duration')
    for n, cfg in roster.items():
        account = n.replace('-', '')  # duel.py names the entrant's game account this way: 16 characters at most, no two alike.
        if (not re.fullmatch('[a-z][a-z0-9-]*', n) or not isinstance(cfg, dict) or len(account) > 16
                or sum(account == other.replace('-', '') for other in roster) > 1):
            parser.error(f'Invalid roster entry: {n}')
        if cfg.keys() - {'model', 'effort'} or any(v is not None and not isinstance(v, str) for v in cfg.values()):
            parser.error(f'{n}: model and effort must be strings')
    run(args, roster)
