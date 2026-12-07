"""Watch a local tournament and open the transcripts and game events for any round."""
import argparse
from functools import partial
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from tournament import RUNS, scores


def page(root, data, number):
    rounds = data['rounds']
    if not (1 <= number <= len(rounds) or number == 0 and not rounds):
        raise ValueError('Unknown round')
    rd = rounds[number - 1] if number else dict(submissions={}, matches=[])
    directory = root / f'round-{number:04d}'
    standings = data.get('standings') or scores(data['entrants'], [])

    def link(path, label):
        if path and path.is_file() and path.resolve().is_relative_to(directory):
            return f'<a href="/{quote(path.relative_to(root).as_posix())}">{escape(label)}</a>'
        return '—'

    rows = []
    for name in sorted(standings, key=lambda n: -standings[n]['points']):
        s = standings[name]
        logs = list((directory / 'preparations').glob(f'{name}-*/{name}.jsonl'))
        log = max(logs, key=lambda p: p.stat().st_mtime_ns, default=None)
        status = 'submitted' if name in rd['submissions'] else 'preparing' if log else 'waiting'
        rows.append(f"<tr><td>{escape(name)}<td>{s['wins']}<td>{s['losses']}<td>{s['draws']}"
                    f"<td>{s['points']}<td>{status}<td>{link(log, 'Transcript')}")
    matches = []
    for m in rd['matches']:
        path = directory / 'matches' / Path(m['path']).name
        result = m.get('winner') or ('draw' if m.get('outcome') == 'draw' else m['status'])
        matches.append(f"<li>{escape(' vs '.join(m['entrants']))} · {escape(result)} · "
                       f"{link(path / 'result.json', 'Result')} · {link(path / 'states.jsonl', 'Events')}")
    nav = [f'<a href="/?round={n}">{n}</a>' for n in range(1, len(rounds) + 1)]
    return f"""<!doctype html><html lang="en"><meta charset=utf-8><meta http-equiv="refresh" content="5">
<title>Duel tournament</title><style>body{{font:16px system-ui;max-width:64rem;margin:2em auto;padding:0 1em}}
th,td{{padding:.35em .7em;text-align:left}}nav{{line-height:1.8}}li{{margin:.5em 0}}</style>
<h1>Duel tournament</h1><p>{escape(data['run_id'])} · {escape(data['status'])} ·
{len(rounds)} of {data['rounds_requested']} rounds started</p><p>{escape(data.get('error') or '')}</p>
<h2>Standings</h2><table><tr><th>Entrant<th>Wins<th>Losses<th>Draws<th>Points<th>Round {number}<th>Log
{''.join(rows)}</table><h2>Round {number} matches</h2><ul>{''.join(matches)}</ul>
<nav>Rounds · <a href="/">Latest</a> · {' · '.join(nav)}</nav></html>"""


class Handler(SimpleHTTPRequestHandler):
    def send_head(self):
        root = Path(self.directory)
        route = urlsplit(self.path)
        if route.path == '/':
            try:
                data = json.loads((root / 'summary.json').read_text())
                number = int(parse_qs(route.query).get('round', [len(data['rounds'])])[0])
                body = page(root, data, number).encode()
            except (ValueError, OSError):
                return self.send_error(404)
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return BytesIO(body)
        path = Path(self.translate_path(route.path)).resolve()
        allowed = ('round-*/preparations/*/*.jsonl', 'round-*/matches/*/result.json', 'round-*/matches/*/states.jsonl')
        if path.is_relative_to(root) and path.is_file() and any(path.relative_to(root).match(p) for p in allowed):
            return super().send_head()
        return self.send_error(404)

    extensions_map = {'.jsonl': 'text/plain; charset=utf-8'}

    def log_message(self, *_):
        pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tournament', type=Path)
    parser.add_argument('--port', type=int, default=8091)
    args = parser.parse_args()
    latest = max(RUNS.glob('*/summary.json'), default=None)
    root = args.tournament or (latest and latest.parent)
    if not root or not (root / 'summary.json').is_file():
        parser.error('Choose a tournament containing summary.json')
    with ThreadingHTTPServer(('127.0.0.1', args.port), partial(Handler, directory=str(root.resolve()))) as server:
        print(f'Dashboard: http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
