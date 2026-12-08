#!/usr/bin/env python3
"""Import both clients' selected builds and run one duel in Gurubashi Arena.

Run python3 local/duel.py [--check] [--seconds 180]. Results: tmp/local/duels/.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import select
import subprocess
import time

STATE = Path(__file__).resolve().parents[1] / 'tmp/local'  # The match lock and the results.
CLIENTS = ('client-1', 'client-2')  # Compose service names; client-1 sends the duel request.


def docker(*args, data=None, check=True):
    """Run a docker command and return its output; a failure raises unless check is off."""
    result = subprocess.run(['docker', *map(str, args)], input=data, capture_output=True, timeout=90)
    if check and result.returncode:
        raise RuntimeError('Docker operation failed: ' + str(args[0]))
    return result.stdout.decode().strip()


def rpc(container, method, params=None, timeout=10):
    """Call a client's control API from inside its container."""
    body = json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=params or {}))
    reply = json.loads(docker('exec', '--user', 'node', container, 'curl', '-fsS', '--max-time', timeout,
                              '-H', 'Content-Type: application/json', '-d', body, 'http://127.0.0.1:8086/rpc'))
    if 'error' in reply:
        raise RuntimeError(method + ' failed: ' + reply['error'].get('message', 'RPC error'))
    return reply['result']


def logout(container):
    """End the client's game session, if it has one, and wait for the client to exit."""
    def running():
        return docker('exec', container, 'pgrep', '-x', 'agent-wow', check=False)

    if running():
        try:
            rpc(container, 'session.logout', timeout=40)
        except RuntimeError:
            pass  # A client that is already leaving has closed its control API.
        deadline = time.monotonic() + 30  # It stops its module's container before it exits.
        while running():
            if time.monotonic() > deadline:
                raise RuntimeError('The game client did not exit after logging out')
            time.sleep(0.5)


def name(prefix='Duel'):
    """A random 12-letter character name from lower-case consonants, each used at most once."""
    return prefix + ''.join(secrets.SystemRandom().sample('bcdfhjklmnpqrstvwxyz', 12 - len(prefix)))


class Console:
    """The world server's console, over docker attach."""

    def __init__(self, container):
        # --sig-proxy=false: Ctrl-C in this script must not be passed on to the server.
        self.process = subprocess.Popen(['docker', 'attach', '--sig-proxy=false', container],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def __call__(self, command):
        """Run one console command; return what the server printed until it finished."""
        fence = name('Fence')  # Looking up a player who cannot exist marks the end of the reply.
        self.process.stdin.write(f'{command}\npinfo {fence}\n'.encode())
        self.process.stdin.flush()
        reply, deadline = b'', time.monotonic() + 30
        while f"Character '{fence}' does not exist.".encode() not in reply:
            ready = select.select([self.process.stdout], [], [], max(0, deadline - time.monotonic()))[0]
            part = ready and os.read(self.process.stdout.fileno(), 65536)
            if not part:
                raise RuntimeError('World console timed out or disconnected')
            reply += part
        return reply.decode(errors='replace')


def staged(state, player):
    """Whether the imported fighter stands on the arena floor with full health and resources."""
    me = state['self']
    # Rage (1) and runic power (6) start empty; the coordinates are the arena floor on map 0.
    return (state['ready'] and state['name'] == player['name'] and state['map_id'] == 0 and me['health']
            and me['health'] == me['max_health'] and me['power'] == (0 if me['power_type'] in (1, 6) else me['max_power'])
            and math.dist(me['position'][:2], (-13277.4, 127.372)) < 5)


def winner(states, players):
    """The winner, once both clients report the same one of the two fighters."""
    names = {state['match']['winner'] for state in states}
    if len(names - {None}) > 1 or names - {None, *(player['name'] for player in players)}:
        raise RuntimeError('The two clients reported inconsistent duel winners')
    return names.pop() if len(names) == 1 else None


def fight(containers, players, seconds, output):
    """Run one match between two logged-in fighters; write result.json and states.jsonl into output."""
    output.mkdir(parents=True)
    started, states = time.monotonic(), []
    result = dict(run_id=output.name, started_at=datetime.now(timezone.utc).isoformat(), players=players,
                  outcome='error', winner=None)
    log = (output / 'states.jsonl').open('w')

    def record(event, character=None, **details):
        """Append one event line to states.jsonl."""
        log.write(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(), run_id=output.name, event=event,
                                  character=character, **details)) + '\n')
        log.flush()

    def wait(done, limit, error=None, connecting=False):
        """Poll both connectors, logging positions, until done(states); False or the error at the limit."""
        nonlocal states
        deadline = time.monotonic() + limit
        while True:
            try:
                states = [rpc(container, 'duel.status') for container in containers]
            except RuntimeError:
                if not connecting:  # Login starts the control API asynchronously.
                    raise
                states = []
            for state, player in zip(states, players):
                x, y, z = (state['self']['position'] or [None] * 3)[:3]
                if x is not None:
                    record('position', player['name'], map_id=int(state['map_id']), x=x, y=y, z=z,
                           elapsed_ms=(time.monotonic() - started) * 1000, state=state)
            if any(state['error'] for state in states):
                raise RuntimeError('; '.join(state['error'] for state in states if state['error']))
            if states and done(states):
                return True
            if time.monotonic() >= deadline:
                if error:
                    raise RuntimeError(error)
                return False
            time.sleep(0.5)

    try:
        record('task_started')
        # Staging: both fighters logged in and untouched in the arena.
        wait(lambda states: all(map(staged, states, players)), 90,
             'Both selected characters did not become ready in Gurubashi Arena', connecting=True)
        for state, player in zip(states, players):
            player['guid'] = state['self']['guid']
        # Each harness starts with the other fighter as its opponent.
        for container, opponent in zip(containers, players[::-1]):
            rpc(container, 'duel.prepare', {'opponent': opponent['guid']})
        wait(lambda states: False, 10)  # Equal time for the two harnesses' pre-duel buffs.
        if not all(state['prepared'] and state['opponent']['known'] for state in states):
            raise RuntimeError('The two harnesses did not become ready with a visible opponent')
        # client-1 challenges; client-2's connector accepts on its own.
        rpc(containers[0], 'duel.challenge')
        print('Duel requested: ' + ' vs '.join(player['name'] for player in players), flush=True)
        wait(lambda states: winner(states, players) or all(state['match']['phase'] == 'fighting' for state in states),
             15, 'The server did not start the duel')
        # The fight: until both report a winner or an ended duel, or the time limit.
        over = wait(lambda states: winner(states, players) or all(state['match']['phase'] == 'finished' for state in states),
                    seconds)
        result['winner'] = winner(states, players)
        if over and not result['winner']:
            raise RuntimeError('The server interrupted the duel without a winner')
        result.update(dict(outcome='finished') if over else dict(outcome='draw', reason='time_limit'))
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        # A result is written whatever happened, and never half-written.
        result.update(states=states, elapsed_ms=(time.monotonic() - started) * 1000)
        (output / 'result.tmp').write_text(json.dumps(result, indent=2) + '\n')
        (output / 'result.tmp').replace(output / 'result.json')
        record('task_finished', elapsed_seconds=result['elapsed_ms'] / 1000,
               outcome='failed' if result['outcome'] == 'error' else 'completed')
        print('Result: ' + str(output / 'result.json'), flush=True)
    print('Winner: ' + result['winner'] if result['winner'] else 'Draw: time limit reached', flush=True)


def containers(*services, project='agent-wow-local'):
    """Find running containers by the labels compose gave them."""
    ids = {service: docker('ps', '-q', '--filter', 'label=com.docker.compose.project=' + project,
                           '--filter', 'label=com.docker.compose.service=' + service) for service in services}
    if not all(ids.values()):
        raise ValueError('Start the local server and both clients with local/run.py up first')
    return ids


def duel(seconds, check, ids=None, output=None, wait=False):
    """Check the build selections; unless check is set, import the fighters, run the match and erase them.

    ids maps each client's name to its container, the challenger first (default: client-1 and client-2).
    output is the result folder. wait queues behind a running match instead of failing.
    """
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))  # One match at a time.
        ids, world = ids or containers(*CLIENTS), containers('worldserver')['worldserver']
        # The catalog as the realm sees it: each build's path, character template and checksum.
        catalog = json.loads(docker('exec', world, 'cat', '/duel-builds/index.json'))
        templates = {'builds/' + entry['build']: entry for entry in catalog['builds']}
        players = []
        for client in ids:  # Each agent names its build in next-match.json.
            choice = json.loads(docker('exec', ids[client], 'sh', '-c', 'cat /workspace/next-match.json || echo null'))
            build = choice.get('build') if isinstance(choice, dict) else None
            if not isinstance(build, str) or build not in templates:
                raise ValueError(client + ': select a supplied builds/<name>/build.json in /workspace/next-match.json')
            players.append(dict(name=name(), build=build, template_sha256=templates[build]['sha256'],
                                catalog_version=catalog['version']))
        print(json.dumps([dict(client=client, build=player['build'].removeprefix('builds/'))
                          for client, player in zip(ids, players)], indent=2), flush=True)
        if check:
            return
        if any(docker('exec', ids[client], 'sh', '-c', 'pgrep -ax codex | grep -Ev " (app|exec)-server"', check=False)
               for client in ids):  # Codex leaves those two daemons running between sessions.
            raise ValueError('Finish and exit Codex in both clients before starting a match')
        for client in ids:  # End any session left from an earlier match.
            logout(ids[client])
        console, created = Console(world), []
        try:
            for client, player in zip(ids, players):
                account, password = client.replace('-', '').upper(), secrets.token_hex(8)
                console(f'account create {account} {password}')  # A fresh password for every match.
                entry = templates[player['build']]
                # Imports the build's character template under the new name.
                load = f"pdump load /duel-builds/{entry['template']} {account} {player['name']}"
                if ('was changed' not in console(f'account set password {account} {password} {password}')
                        or 'loaded successfully' not in console(load)):
                    raise RuntimeError('Could not import ' + entry['build'])
                created.append((client, player['name']))  # Erased in the cleanup below, whatever happens next.
                # local-client reads its fighter's name and build from character.json, then logs in.
                docker('exec', '-i', '--user', 'node', ids[client], 'sh', '-c', 'cat > /workspace/character.json',
                       data=json.dumps(player).encode())
                docker('exec', '-d', '--user', 'node', '-e', 'WOW_ACCOUNT=' + account, '-e', 'WOW_PASSWORD=' + password,
                       ids[client], 'local-client')
                print(f"{client}: imported {entry['build']} as {player['name']}", flush=True)
            run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + secrets.token_hex(3)
            fight(list(ids.values()), players, seconds, output or STATE / 'duels' / run_id)
        finally:
            failed = []
            for client, character in created:
                try:
                    try:
                        logout(ids[client])
                    except RuntimeError:
                        pass  # Erasing a character also kicks an unresponsive session.
                    if 'deleted' not in console('character erase ' + character):
                        raise RuntimeError('Native character removal failed')
                    docker('exec', '--user', 'node', ids[client], 'rm', '-f', '/workspace/character.json')
                except Exception:
                    failed.append(character)
            console.process.kill()  # docker attach ignores SIGTERM; the server itself keeps running.
            if failed:
                raise RuntimeError('Could not clean up match characters: ' + ', '.join(failed))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Only check both build selections')
    parser.add_argument('--seconds', type=int, default=180, help='Maximum fighting time (default: 180 seconds)')
    args = parser.parse_args()
    try:
        duel(args.seconds, args.check)
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
