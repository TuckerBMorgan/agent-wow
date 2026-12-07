#!/usr/bin/env python3
"""Import the two selected canonical characters and hold the lock through their duel."""
import fcntl
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import select
import subprocess
import sys
import time

from catalog import BUILDS

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / 'tmp/local/provision'
CLIENTS = ('client-1', 'client-2')
BASE = ('compose', '--env-file', ROOT / 'tmp/local/.env', '-f', ROOT / 'local/compose.yaml')


@contextmanager
def match_lock(acquire=True, wait=False, directory=STATE):
    if not acquire:
        yield
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


def docker(*args, data=None, timeout=90):
    result = subprocess.run(['docker', *map(str, args)], input=data, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('Docker operation failed: ' + str(args[0]))
    return result.stdout


def save(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, indent=2) + '\n')
    temp.replace(path)


def client_ids(names=(*CLIENTS, 'worldserver'), compose=BASE):
    ids = {n: docker(*compose, 'ps', '-q', n).decode().strip() for n in names}
    if not all(ids.values()):
        raise ValueError('Start the local realm and clients with python3 local/run.py up')
    return ids


def tournament_clients(state, data):
    base = client_ids()
    if data.get('base_clients'):
        return base
    world, names = base['worldserver'], data['entrants']
    env, config = state / '.env', state / 'compose.json'
    if not config.exists():
        realm = json.loads(docker(*BASE, 'config', '--format', 'json'))
        client = realm['services']['client-1']
        runtime = {k: client[k] for k in ('image', 'privileged', 'tmpfs', 'healthcheck', 'networks')}
        services, volumes = {}, {}
        settings = {'ARENA_NETWORK': realm['networks']['game']['name']}
        prefix = 'T' + secrets.token_hex(3).upper()
        for i, name in enumerate(names):
            key = name.upper().replace('-', '_')
            settings.update({key + '_ACCOUNT': prefix + str(i), key + '_PASSWORD': secrets.token_hex(8)})
            mounts = {name + '-workspace': '/workspace', name + '-home': '/home/node', name + '-modules': '/var/lib/docker'}
            volumes.update(dict.fromkeys(mounts, {}))
            services[name] = dict(runtime, volumes=[f'{v}:{dst}' for v, dst in mounts.items()] + [f'{BUILDS}:/workspace/builds:ro'],
                                  environment={f'WOW_{k}': '${' + key + '_' + k + '}' for k in ('ACCOUNT', 'PASSWORD')})
        if not env.exists():  # Existing tournaments already have their account credentials.
            temp = state / '.env.tmp'
            temp.write_text(''.join(f'{k}={v}\n' for k, v in settings.items()))
            temp.chmod(0o600)
            temp.replace(env)
        save(config, dict(services=services, volumes=volumes, networks={'game': dict(external=True, name='${ARENA_NETWORK}')}))
    compose = ('compose', '--env-file', env, '-p', data['project'], '-f', config)
    docker(*compose, 'up', '-d', '--wait', '--wait-timeout', '240', '--no-recreate', '--pull', 'never', timeout=300)
    ids = client_ids(names, compose)
    if not (data.get('setup_complete') and data.get('accounts_ready')):
        subprocess.run([sys.executable, ROOT / 'local/harness/install.py', '--skip-build', '--containers', *ids.values()], check=True)
        auth = docker('exec', '--user', 'node', base['client-1'], 'cat', '/home/node/.codex/auth.json')
        with match_lock(wait=True), closing(Console(world)) as console:
            for cid in ids.values():
                docker('exec', '-i', '--user', 'node', cid, 'sh', '-ec',
                       'umask 077; mkdir -p ~/.codex; cat > ~/.codex/auth.json', data=auth)
                account, password = docker('exec', cid, 'printenv', 'WOW_ACCOUNT', 'WOW_PASSWORD').decode().splitlines()
                reply = console.command(f'account create {account} {password}').lower()
                if 'account created' not in reply and 'already exist' not in reply:
                    raise RuntimeError(f'Could not create tournament account {account}')
        data.update(setup_complete=True, accounts_ready=True)
        save(state / 'summary.json', data)
    return dict(ids, worldserver=world)


def rpc(container, method, params=None, timeout=10):
    body = json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=params or {}))
    reply = json.loads(docker('exec', '--user', 'node', container, 'curl', '-fsS',
        '--max-time', str(timeout), '-H', 'Content-Type: application/json', '-d', body,
        'http://127.0.0.1:8086/rpc'))
    if 'error' in reply:
        raise RuntimeError(method + ' failed: ' + reply['error'].get('message', 'RPC error'))
    return reply['result']


def process_running(container, name):
    if name == 'codex':
        # Codex's persistent server can outlive the interactive or exec client.
        lines = docker('exec', container, 'sh', '-c', 'pgrep -ax codex || true').decode().splitlines()
        return any(len(parts) < 3 or parts[2] not in ('app-server', 'exec-server')
                   for parts in (line.split() for line in lines))
    return json.loads(docker('exec', container, 'sh', '-c',
        'pgrep -x "$1" >/dev/null && echo true || echo false', 'sh', name))


def character_name(prefix='Duel'):
    return prefix + ''.join(secrets.SystemRandom().sample('bcdfhjklmnpqrstvwxyz', 12 - len(prefix)))


class Console:
    def __init__(self, container):
        self.process = subprocess.Popen(['docker', 'attach', '--sig-proxy=false', container],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def command(self, command):
        if '\n' in command or '\r' in command:
            raise ValueError('Console command must be one line')
        marker = character_name('Fence')
        end = ("Character '" + marker + "' does not exist.").encode()
        self.process.stdin.write((command + '\npinfo ' + marker + '\n').encode())
        self.process.stdin.flush()
        reply, deadline = b'', time.monotonic() + 30
        # A unique read-only command marks completion despite unrelated console output.
        while end not in reply:
            if not select.select([self.process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                raise RuntimeError('World console timed out')
            part = os.read(self.process.stdout.fileno(), 65536)
            if not part:
                raise RuntimeError('World console disconnected')
            reply += part
        return reply.decode(errors='replace')

    def close(self):
        self.process.terminate()  # --sig-proxy=false keeps the server running.
        try:
            self.process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()


def run(check=False, on_ready=None, acquire_lock=True, clients=CLIENTS, containers=None, state=STATE):
    state.mkdir(parents=True, exist_ok=True)
    catalog = json.loads((BUILDS / 'index.json').read_text())
    choices = {'builds/' + entry['build']: entry for entry in catalog['builds']}
    with match_lock(acquire_lock):
        ids = containers or client_ids((*clients, 'worldserver'))
        plans = []
        for client in clients:
            selected_exists = docker('exec', '--user', 'node', ids[client], 'sh', '-c',
                'if [ -f /workspace/next-match.json ]; then printf yes; fi').strip() == b'yes'
            if not selected_exists:
                raise ValueError(client + ': missing /workspace/next-match.json; '
                    'select a supplied build and prepare modules/duel/harness.py before starting a duel')
            selected = json.loads(docker('exec', '--user', 'node', ids[client], 'cat', '/workspace/next-match.json'))
            if not isinstance(selected, dict) or not isinstance(selected.get('build'), str) or selected['build'] not in choices:
                raise ValueError(client + ': select a supplied builds/<name>/build.json')
            account = docker('exec', ids[client], 'printenv', 'WOW_ACCOUNT').decode().strip()
            if not re.fullmatch(r'[A-Z0-9]{1,16}', account):
                raise ValueError('Unexpected local player account name')
            plans.append((client, account, choices[selected['build']]))
        print(json.dumps([dict(client=c, build=e['build']) for c, _, e in plans], indent=2), flush=True)
        if check:
            return
        if any(process_running(ids[c], 'codex') for c in clients):
            raise ValueError('Finish and exit Codex in both clients before starting a match')
        for client in clients:
            if process_running(ids[client], 'agent-wow'):
                rpc(ids[client], 'session.logout', timeout=40)
        console = Console(ids['worldserver'])
        created, players = [], []
        try:
            for client, account, entry in plans:
                name = character_name()
                reply = console.command('pdump load /duel-builds/' + entry['template'] + ' ' + account + ' ' + name)
                if 'Character loaded successfully!' not in reply:
                    raise RuntimeError('Native template import failed for ' + entry['build'])
                created.append((client, name))
                player = dict(name=name, build='builds/' + entry['build'], template_sha256=entry['sha256'], catalog_version=catalog['version'])
                target = state / (client + '-character.json')
                save(target, player)
                target.chmod(0o644)
                docker('cp', target, ids[client] + ':/workspace/character.json')
                docker('exec', '-d', '--user', 'node', '--workdir', '/workspace', ids[client], '/usr/local/bin/local-client')
                players.append(player)
                print(client + ': imported ' + entry['build'] + ' as ' + name, flush=True)
            if on_ready:
                return on_ready(ids, players)
        finally:
            errors = []
            try:
                for client, name in created:
                    try:
                        try:
                            if process_running(ids[client], 'agent-wow'):
                                rpc(ids[client], 'session.logout', timeout=40)
                        except RuntimeError:
                            pass  # Native erase also kicks an unresponsive game session.
                        reply = console.command('character erase ' + name)
                        if 'deleted' not in reply.lower():
                            raise RuntimeError('Native character removal failed')
                        docker('exec', '--user', 'node', ids[client], 'rm', '-f', '/workspace/character.json')
                    except Exception:
                        errors.append(name)
            finally:
                console.close()
            if errors:
                raise RuntimeError('Could not clean up match characters: ' + ', '.join(errors))


if __name__ == '__main__':
    raise SystemExit('Use python3 local/duel.py [--check] [--seconds 180]')
