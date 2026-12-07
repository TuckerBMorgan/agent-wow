"""Prepare entrants in parallel, duel every pair, and return feedback after each round."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from itertools import combinations
import json
from pathlib import Path
import re
import secrets

import duel
import prepare
import provision
from provision import ROOT, match_lock, save

RUNS = ROOT / 'tmp/local/tournaments'


def scores(names, matches):
    table = {n: dict(wins=0, losses=0, draws=0, points=0) for n in names}
    for m in matches:
        if m['status'] == 'finished':
            for n in m['entrants']:
                outcome = 'draws' if m['winner'] is None else 'wins' if n == m['winner'] else 'losses'
                table[n][outcome] += 1
                table[n]['points'] += {'wins': 1, 'draws': 0.5, 'losses': 0}[outcome]
    return table


def play_match(directory, data, rd, ids, pair):
    match = next((m for m in reversed(rd['matches']) if set(m['entrants']) == set(pair)), None)
    if match and match['status'] == 'finished':
        return
    result = None
    if match and match['status'] == 'dueling':  # Interrupted: count the fight if it had written its result.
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
            provision.run(clients=pair, containers=ids, acquire_lock=False,
                          on_ready=lambda containers, players: duel.fight(containers, players, data['seconds'], path))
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
        pending = {n: prompts[n] for n in roster if n not in rd['submissions']}
        with closing(prepare.turns(ids, roster, data['sessions'], pending, directory / 'preparations')) as turns:
            for n, out in turns:
                save(checkpoint, data)
                provision.run(check=True, clients=(n,), containers=ids, acquire_lock=False)
                archive = directory / (n + '-submission.tar.gz')
                digest = prepare.snapshot(ids[n], archive)
                rd['submissions'][n] = dict(sha256=digest, archive=str(archive), preparation=str(out))
                save(checkpoint, data)
        target = f'/workspace/feedback/{state.name}/round-{i + 1:04d}'
        pairs = list(combinations(roster, 2))
        offset = i % len(pairs)
        data['status'] = rd['status'] = 'dueling'
        with match_lock(wait=True):
            for pair in pairs[offset:] + pairs[:offset]:
                play_match(directory, data, rd, ids, pair[::-1] if i % 2 else pair)
                data['standings'] = scores(roster, (m for r in rounds for m in r['matches']))
                save(checkpoint, data)
        for m in rd['matches']:
            if m['status'] == 'finished':
                prepare.deliver(ids, m['entrants'], m['path'], target + '/' + '-vs-'.join(m['entrants']))
        rd.update(status='finished', feedback=target, results=scores(roster, rd['matches']))
        save(checkpoint, data)
        print(f'Round {i + 1} finished: {data["standings"]}', flush=True)


def run(args, roster):
    state = args.resume.resolve() if args.resume else RUNS / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + secrets.token_hex(3))
    checkpoint = state / 'summary.json'
    if args.resume and not checkpoint.is_file():
        raise ValueError(f'Missing tournament checkpoint: {checkpoint}')
    with match_lock(directory=state):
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
            play(state, data, provision.tournament_clients(state, data))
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
    roster = {} if args.resume else dict.fromkeys(provision.CLIENTS, {}) if args.base else json.loads(args.roster.read_text())
    if not args.resume and (not isinstance(roster, dict) or len(roster) < 2 or args.rounds < 1 or args.seconds < 1):
        parser.error('Need a roster of at least two entrants, one round, and a positive duel duration')
    for n, cfg in roster.items():
        if not re.fullmatch('[a-z][a-z0-9-]*', n) or n == 'worldserver' or not isinstance(cfg, dict):
            parser.error(f'Invalid roster entry: {n}')
        if cfg.keys() - {'model', 'effort'} or any(v is not None and not isinstance(v, str) for v in cfg.values()):
            parser.error(f'{n}: model and effort must be strings')
    run(args, roster)
