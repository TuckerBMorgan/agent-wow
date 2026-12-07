"""Continue the two existing clients using their most recent duel as feedback."""
import json
from pathlib import Path

import prepare
import tournament
from provision import CLIENTS, ROOT


def latest_duel():
    paths = list((ROOT / 'tmp/local/duels').glob('*/result.json'))
    for summary in tournament.RUNS.glob('*/summary.json'):
        data = json.loads(summary.read_text())
        if data.get('base_clients'):
            paths.extend(Path(m['path']) / 'result.json' for r in data['rounds'] for m in r['matches'] if m['status'] == 'finished')
    for path in sorted((p for p in paths if p.exists()), key=lambda p: p.stat().st_mtime, reverse=True):
        if prepare.completed_result(path.parent):
            return path.parent
    raise ValueError('Supply --feedback or complete a duel first')


if __name__ == '__main__':
    args = tournament.options(prepare.parser(__doc__), rounds=10)
    if not args.resume:
        args.feedback = (args.feedback or latest_duel()).resolve()
    if args.check:
        if args.resume:
            args.feedback = json.loads((args.resume / 'summary.json').read_text())['initial_feedback']
        prepare.prepare_pair(args, check_build=True)
    else:
        tournament.run(args, dict.fromkeys(CLIENTS, dict(model=args.model, effort=args.effort)), args.feedback)
