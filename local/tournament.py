"""Prepare entrants in parallel, duel every pair, and return feedback after each round."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import io
from itertools import combinations
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tarfile

import duel
import prepare
import provision
from provision import CLIENTS, ROOT, docker, match_lock, save

RUNS = ROOT / 'tmp/local/tournaments'


def setup(state, data):
    ids = prepare.base_clients()
    if data.get('base_clients'):
        return ids
    prefixes = {name: name.upper().replace('-', '_') for name in data['entrants']}
    world = ids['worldserver']
    env = state / '.env'
    if not env.exists():
        networks = json.loads(docker('inspect', world))[0]['NetworkSettings']['Networks']
        prefix = 'T' + secrets.token_hex(3).upper()
        values = {'ARENA_NETWORK': next(n for n in networks if n.endswith('_game'))}
        for i, stem in enumerate(prefixes.values()):
            values[stem + '_ACCOUNT'] = prefix + str(i)
            values[stem + '_PASSWORD'] = secrets.token_hex(8)
        env.write_text(''.join(f'{k}={v}\n' for k, v in values.items()))
        env.chmod(0o600)
    values = dict(line.split('=', 1) for line in env.read_text().splitlines())
    services, volumes = {}, {}
    for name, stem in prefixes.items():
        mounts = {name + '-workspace': '/workspace', name + '-home': '/home/node', name + '-modules': '/var/lib/docker'}
        volumes.update(dict.fromkeys(mounts, {}))
        services[name] = dict(image='agent-wow-clients:local', privileged=True, networks=['game'], tmpfs=['/run:mode=0755'],
            healthcheck=dict(test=['CMD', 'docker', 'info'], interval='5s', timeout='5s', retries=36),
            volumes=[f'{v}:{path}' for v, path in mounts.items()] + [f'{provision.BUILDS}:/workspace/builds:ro'],
            environment={f'WOW_{key}': '${' + stem + '_' + key + '}' for key in ('ACCOUNT', 'PASSWORD')})
    config = state / 'compose.json'
    save(config, dict(services=services, volumes=volumes, networks={'game': dict(external=True, name=values['ARENA_NETWORK'])}))
    compose = ('compose', '--env-file', env, '-p', data['project'], '-f', config)
    docker(*compose, 'up', '-d', '--wait', '--wait-timeout', '240', '--no-recreate', '--pull', 'never', timeout=300)
    clients = {n: docker(*compose, 'ps', '-q', n).decode().strip() for n in prefixes}
    if not data.get('setup_complete'):
        subprocess.run([sys.executable, str(ROOT / 'local/harness/install.py'), '--skip-build', '--containers', *clients.values()], check=True)
        auth = docker('exec', '--user', 'node', ids['client-1'], 'cat', '/home/node/.codex/auth.json')
        for cid in clients.values():
            docker('exec', '-i', '--user', 'node', cid, 'sh', '-ec',
                   'umask 077; mkdir -p ~/.codex; cat > ~/.codex/auth.json', data=auth)
        data['setup_complete'] = True
        save(state / 'summary.json', data)
    if not data.get('accounts_ready'):
        with match_lock(wait=True), closing(provision.Console(world)) as console:
            for stem in prefixes.values():
                reply = console.command(f"account create {values[stem + '_ACCOUNT']} {values[stem + '_PASSWORD']}").lower()
                if 'account created' not in reply and 'already exist' not in reply:
                    raise RuntimeError('Could not create tournament account')
        data['accounts_ready'] = True
        save(state / 'summary.json', data)
    return dict(clients, worldserver=world)


def snapshot(cid):
    payload = docker('exec', '--user', 'node', cid, 'tar', '--exclude=__pycache__', '--exclude=node_modules',
                     '--exclude=.git', '--exclude=.venv', '-czf', '-', '-C', '/workspace', 'modules', 'scripts', 'next-match.json')
    # Hash contents rather than tar timestamps; keep compatibility with saved submissions.
    digest = hashlib.sha256()
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        for m in sorted(archive.getmembers(), key=lambda m: m.name):
            if not m.isdir():
                digest.update(m.name.encode() + b'\0' + m.type + b'\0')
                digest.update(archive.extractfile(m).read() if m.isfile() else m.linkname.encode())
                digest.update(b'\0')
    return payload, digest.hexdigest()


def scores(names, matches, feedback=None):
    table = {n: dict(wins=0, losses=0, draws=0, points=0) for n in names}
    for m in matches:
        if m['status'] == 'finished':
            pair = m['entrants']
            for n, opponent in zip(pair, reversed(pair)):
                outcome = 'draws' if m['winner'] is None else 'wins' if n == m['winner'] else 'losses'
                table[n][outcome] += 1
                table[n]['points'] += {'wins': 1, 'draws': 0.5, 'losses': 0}[outcome]
                if feedback:
                    log = dict(opponent=opponent, outcome=outcome, directory=feedback + '/' + '-vs-'.join(pair))
                    table[n].setdefault('matches', []).append(log)
    return table


def match_result(directory, data, rd, ids, pair):
    previous = next((m for m in reversed(rd['matches']) if set(m['entrants']) == set(pair)), None)
    if previous and previous['status'] == 'finished':
        return
    if previous and previous['status'] == 'dueling':
        try:
            result = prepare.feedback(previous['path'])
        except (OSError, KeyError, ValueError):
            previous['status'] = 'error'
        else:
            return previous, result
    match = dict(entrants=list(pair), status='dueling')
    path = directory / 'matches' / ('-vs-'.join(pair) + '-' + secrets.token_hex(3))
    match['path'] = str(path)
    rd['matches'].append(match)
    data['status'] = rd['status'] = 'dueling'
    save(directory.parent / 'summary.json', data)
    for name in pair:
        if snapshot(ids[name])[1] != rd['submissions'][name]['sha256']:
            raise RuntimeError(f'{name}: submission changed during the round')
    try:
        provision.run(clients=pair, containers=ids, state=directory, acquire_lock=False,
            on_ready=lambda clients, players: duel.fight(clients, players, data['seconds'], clients=pair, output=path))
    except Exception as exc:
        match.update(status='error', error=str(exc))
        raise
    return match, prepare.feedback(path)


def play(state, data, ids):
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
        prompts = dict.fromkeys(roster, prepare.PROMPT)
        if i:
            last = rounds[i - 1]
            prompt = ('You won {wins}, lost {losses}, and drew {draws} duels last round; '
                      f'review the logs in {last["feedback"]}/ and improve your harness for the next round.')
            prompts = {n: prompt.format(**last['results'][n]) for n in roster}
        elif data.get('initial_feedback'):
            path = Path(data['initial_feedback'])
            prompts = prepare.deliver(ids, CLIENTS, path, '/workspace/feedback/' + path.name)
        pending = {n: prompts[n] for n in roster if n not in rd['submissions']}
        with closing(prepare.turns(ids, roster, data['sessions'], pending, directory / 'preparations')) as turns:
            for n, session, out in turns:
                data['sessions'][n] = session
                save(checkpoint, data)
                provision.run(check=True, clients=(n,), containers=ids, state=directory, acquire_lock=False)
                payload, digest = snapshot(ids[n])
                archive = directory / (n + '-submission.tar.gz')
                archive.write_bytes(payload)
                rd['submissions'][n] = dict(sha256=digest, archive=str(archive), preparation=str(out))
                save(checkpoint, data)
        target = f'/workspace/feedback/{state.name}/round-{i + 1:04d}'
        pairs = list(combinations(roster, 2))
        offset = i % len(pairs)
        with match_lock(acquire=not data.get('base_clients'), wait=True):
            for pair in pairs[offset:] + pairs[:offset]:
                if i % 2 and not data.get('base_clients'):
                    pair = pair[::-1]
                played = match_result(directory, data, rd, ids, pair)
                if played is None:
                    continue
                match, result = played
                winner = next((n for n, p in zip(match['entrants'], result['players']) if p['name'] == result['winner']), None)
                match.update(status='finished', winner=winner, outcome=result['outcome'])
                data['standings'] = scores(roster, (m for r in rounds for m in r['matches']))
                save(checkpoint, data)
        results = scores(roster, rd['matches'], target)
        for m in rd['matches']:
            if m['status'] == 'finished':
                prepare.deliver(ids, m['entrants'], m['path'], target + '/' + '-vs-'.join(m['entrants']))
        for n, summary in results.items():
            docker('exec', '-i', '--user', 'node', ids[n], 'tee', target + '/summary.json', data=json.dumps(summary).encode())
        rd.update(status='finished', feedback=target, results=results)
        save(checkpoint, data)
        print(f'Round {i + 1} finished: {data["standings"]}', flush=True)


def latest_duel():
    paths = list((ROOT / 'tmp/local/duels').glob('*/result.json'))
    for summary in RUNS.glob('*/summary.json'):
        data = json.loads(summary.read_text())
        if data.get('base_clients'):
            paths.extend(Path(m['path']) / 'result.json' for r in data['rounds'] for m in r['matches'] if m['status'] == 'finished')
    for path in sorted((p for p in paths if p.exists()), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            prepare.feedback(path.parent)
            return path.parent
        except (ValueError, KeyError, OSError):
            continue
    raise ValueError('Supply --feedback or complete a duel first')


def main(improve=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds', '--steps', type=int, default=10 if improve else 100)
    parser.add_argument('--seconds', type=int, default=180)
    parser.add_argument('--resume', type=Path)
    parser.add_argument('--model', help='Override the Codex model for every entrant')
    if improve:
        parser.add_argument('--feedback', type=Path)
        parser.add_argument('--effort', choices=('low', 'medium', 'high'))
        parser.add_argument('--check', action='store_true')
    else:
        parser.add_argument('--roster', type=Path, default=Path(__file__).with_name('roster.json'), help='JSON mapping entrant names to Codex model and effort')
    args = parser.parse_args()
    if args.rounds < 1 or args.seconds < 1:
        parser.error('Round count and duel duration must be positive')
    if args.resume:
        state = args.resume.resolve()
        data = json.loads((state / 'summary.json').read_text())
    else:
        roster = dict.fromkeys(CLIENTS, dict(model=args.model, effort=args.effort)) if improve else json.loads(args.roster.read_text())
        if (not isinstance(roster, dict) or len(roster) < 2 or any(not re.fullmatch('[a-z][a-z0-9-]*', n)
                or n == 'worldserver' or not isinstance(opts, dict) for n, opts in roster.items())):
            parser.error('Supply at least two distinct client names with model settings')
        for n, cfg in roster.items():
            if cfg.keys() - {'model', 'effort'} or any(v is not None and not isinstance(v, str) for v in cfg.values()):
                parser.error(f'{n}: model and effort must be strings')
            if args.model:
                cfg['model'] = args.model
        state = RUNS / prepare.run_id()
        data = dict(run_id=state.name, project='agent-wow-tournament-'+state.name.lower(), entrants=roster,
                    rounds_requested=args.rounds, seconds=args.seconds, base_clients=improve, sessions={}, rounds=[])
        if improve:
            data['initial_feedback'] = str((args.feedback or latest_duel()).resolve())
    with match_lock(acquire=bool(data.get('base_clients'))):
        if improve and args.check:
            ids = prepare.base_clients()
            prepare.feedback(data['initial_feedback'])
            for n in CLIENTS:
                prepare.ready(ids[n])
                prepare.previous_session(ids[n])
            provision.run(check=True, acquire_lock=False)
            return
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (state / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.resume:
                data = json.loads((state / 'summary.json').read_text())
            if data.get('status') == 'finished':
                return
            data.pop('error', None)
            data['status'] = 'setting_up'
            save(state / 'summary.json', data)
            print(f'Tournament: {state}', flush=True)
            try:
                ids = setup(state, data)
                if data.get('base_clients') and not data['sessions']:
                    data['sessions'] = {n: prepare.previous_session(ids[n]) for n in CLIENTS}
                    save(state / 'summary.json', data)
                play(state, data, ids)
                data['status'] = 'finished'
            except BaseException as exc:
                data.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed', error=str(exc))
                raise
            finally:
                save(state / 'summary.json', data)


if __name__ == '__main__':
    main()
