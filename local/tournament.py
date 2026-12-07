"""Prepare entrants in parallel, duel every pair, and return feedback after each round."""
import argparse
from contextlib import closing
from itertools import combinations
import json
from pathlib import Path
import re
import secrets

import duel
import prepare
import provision
from provision import CLIENTS, ROOT, docker, match_lock, save

RUNS = ROOT / 'tmp/local/tournaments'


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


def play_match(directory, data, rd, ids, pair):
    match = next((m for m in reversed(rd['matches']) if set(m['entrants']) == set(pair)), None)
    if match and match['status'] == 'finished':
        return
    result = None
    if match and match['status'] == 'dueling':
        result = prepare.completed_result(match['path'])
        if result is None:
            match['status'] = 'error'
    if result is None:
        for n in pair:
            if prepare.snapshot(ids[n]) != rd['submissions'][n]['sha256']:
                raise RuntimeError(f'{n}: submission changed during the round')
        path = directory / 'matches' / ('-vs-'.join(pair) + '-' + secrets.token_hex(3))
        match = dict(entrants=list(pair), status='dueling', path=str(path))
        rd['matches'].append(match)
        save(directory.parent / 'summary.json', data)
        try:
            provision.run(clients=pair, containers=ids, state=directory, acquire_lock=False,
                          on_ready=lambda clients, players: duel.fight(clients, players, data['seconds'], clients=pair, output=path))
        except Exception as exc:
            match.update(status='error', error=str(exc))
            raise
        result = prepare.feedback(path)
    entrants = {p['name']: n for p, n in zip(result['players'], match['entrants'])}
    match.update(status='finished', winner=entrants.get(result['winner']), outcome=result['outcome'])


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
            for n, out in turns:
                save(checkpoint, data)
                provision.run(check=True, clients=(n,), containers=ids, state=directory, acquire_lock=False)
                archive = directory / (n + '-submission.tar.gz')
                digest = prepare.snapshot(ids[n], archive)
                rd['submissions'][n] = dict(sha256=digest, archive=str(archive), preparation=str(out))
                save(checkpoint, data)
        target = f'/workspace/feedback/{state.name}/round-{i + 1:04d}'
        pairs = list(combinations(roster, 2))
        offset = i % len(pairs)
        data['status'] = rd['status'] = 'dueling'
        with match_lock(acquire=not data.get('base_clients'), wait=True):
            for pair in pairs[offset:] + pairs[:offset]:
                if i % 2 and not data.get('base_clients'):
                    pair = pair[::-1]
                play_match(directory, data, rd, ids, pair)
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


def options(parser, rounds):
    parser.add_argument('--rounds', '--steps', type=int, default=rounds)
    parser.add_argument('--seconds', type=int, default=180)
    parser.add_argument('--resume', type=Path)
    return parser.parse_args()


def run(args, roster, feedback=None):
    if args.rounds < 1 or args.seconds < 1:
        raise ValueError('Round count and duel duration must be positive')
    state = args.resume.resolve() if args.resume else RUNS / prepare.run_id()
    checkpoint = state / 'summary.json'
    if args.resume and not checkpoint.is_file():
        raise ValueError(f'Missing tournament checkpoint: {checkpoint}')
    with match_lock(directory=state):
        if args.resume:
            data = json.loads(checkpoint.read_text())
        else:
            data = dict(run_id=state.name, project='agent-wow-tournament-' + state.name.lower(), entrants=roster,
                        rounds_requested=args.rounds, seconds=args.seconds, base_clients=feedback is not None,
                        initial_feedback=str(feedback) if feedback else None, sessions={}, rounds=[])
        if data.get('status') == 'finished':
            return
        with match_lock(acquire=bool(data.get('base_clients'))):
            data.pop('error', None)
            data['status'] = 'setting_up'
            save(checkpoint, data)
            print(f'Tournament: {state}', flush=True)
            try:
                ids = provision.tournament_clients(state, data)
                if data.get('base_clients') and not data['sessions']:
                    data['sessions'] = {n: prepare.previous_session(ids[n]) for n in CLIENTS}
                play(state, data, ids)
                data['status'] = 'finished'
            except BaseException as exc:
                data.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed', error=str(exc))
                raise
            finally:
                save(checkpoint, data)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', help='Override the Codex model for every entrant')
    parser.add_argument('--roster', type=Path, default=Path(__file__).with_name('roster.json'))
    args = options(parser, rounds=100)
    roster = {} if args.resume else json.loads(args.roster.read_text())
    if not args.resume and (not isinstance(roster, dict) or len(roster) < 2):
        parser.error('Roster must map at least two entrant names to their settings')
    for n, cfg in roster.items():
        if not re.fullmatch('[a-z][a-z0-9-]*', n) or n == 'worldserver' or not isinstance(cfg, dict):
            parser.error(f'Invalid roster entry: {n}')
        if cfg.keys() - {'model', 'effort'} or any(v is not None and not isinstance(v, str) for v in cfg.values()):
            parser.error(f'{n}: model and effort must be strings')
        if args.model:
            cfg['model'] = args.model
    run(args, roster)
