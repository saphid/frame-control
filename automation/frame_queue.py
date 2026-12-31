#!/usr/bin/env python3
"""Durable, single-Frame queue for trusted read-only CI checks."""
import argparse
import ast
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

HERE = Path(__file__).resolve().parent
CHECKS = HERE / 'frame_checks'
OPERATORS = HERE.parent / 'operator-checks'
DEFAULT = Path.home() / '.local/state/frame-queue'


def source(name):
    # Only the runner installation supplies code. Never check out or execute a submitted ref.
    if not re.fullmatch('[a-z][a-z0-9_-]{0,63}', name):
        raise ValueError('invalid check name')
    path = CHECKS / (name + '.py')
    operator = OPERATORS / path.name
    legacy = HERE.parent / 'legacy-checks' / path.name
    inherited = (legacy.is_file() and operator.is_file() and not operator.is_symlink()
                 and operator.samefile(legacy))
    if not inherited and (operator.exists() or operator.is_symlink()):
        if path.exists() or path.is_symlink():
            raise ValueError('operator and managed checks have the same name')
        path = operator
    if path.is_symlink() or not path.is_file():
        raise ValueError('check is not installed')
    code = path.read_text(encoding='utf-8')
    if name == 'status':
        # Include the exact application helper in the queued fingerprint.
        helper = (HERE.parent / 'ui/frame_status.py').read_text(encoding='utf-8')
        code = f"api = {{'__name__': 'frame_status'}}\nexec({helper!r}, api)\n" + code
    return code


def digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


def smoke_preflight():
    # Share the sensor probe without installing the smoke runner's UI dependencies.
    smoke = HERE.parent / 'tests/smoke/frame_smoke.py'
    for node in ast.parse(smoke.read_text(encoding='utf-8')).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', None) == 'PREFLIGHT':
            sensors = ast.literal_eval(node.value)
            ui = HERE.parent / 'ui'
            status = (ui / 'frame_status.py').read_text(encoding='utf-8')
            steam = (ui / 'frame_steam.py').read_text(encoding='utf-8')
            return (HERE / 'frame_idle.py').read_text(encoding='utf-8') + f'''
status, steam = {{'__name__': 'frame_status'}}, {{'__name__': 'frame_steam'}}
exec({status!r}, status)
exec({steam!r}, steam)
print(json.dumps(sample({sensors!r}, status['battery'], steam['Page'])))
'''
    raise ValueError('missing smoke preflight')


def dispatch(code, preflight=None):
    if preflight is None:
        preflight = smoke_preflight()
    program = (HERE / 'frame_probe.py').read_text(encoding='utf-8') + f'\nmain({preflight!r}, {code!r})\n'
    try:
        result = subprocess.run(
            ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=7', '-o', 'ControlPath=none',
             '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no', '-o', 'ClearAllForwardings=yes',
             'frame', 'python3 -I -'],
            input=program.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=75)
    except subprocess.TimeoutExpired:
        return 'queued', 'connection timed out'
    except OSError:
        return 'failed', 'could not start SSH'
    if result.returncode == 255:
        return 'queued', 'Frame unreachable or SSH refused'
    if result.returncode == 0:
        try:
            reply = json.loads(result.stdout)
            if not isinstance(reply, list):
                raise ValueError
            state, detail = reply
            if state in ('queued', 'failed', 'passed') and isinstance(detail, str):
                return state, ''.join(c for c in detail[:512] if c.isprintable())
        except (ValueError, TypeError):
            pass
    return 'failed', 'invalid probe response or lock cleanup failed'


def enqueue(db, args):
    signature = digest(source(args.check))
    key = args.check, args.issue, args.ref
    with db:
        db.execute('INSERT OR IGNORE INTO jobs (name, issue, ref, sha) VALUES (?,?,?,?)', (*key, signature))
        job = db.execute('SELECT * FROM jobs WHERE name=? AND issue=? AND ref=?', key).fetchone()
        if job['sha'] != signature:
            raise ValueError('check changed, use a new ref')
        return job


def tick(db, folder):
    import fcntl
    # A crash releases flock. The next worker can safely repeat a read-only check.
    with (folder / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if (folder / 'review-hold').exists() or (folder / 'paused').exists():
            return None
        with db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute("SELECT * FROM jobs WHERE state IN ('queued','running') ORDER BY id LIMIT 1").fetchone()
            if not job:
                return None
            db.execute("""UPDATE jobs SET state='running', attempts=attempts+1, detail='',
                          updated=CURRENT_TIMESTAMP WHERE id=?""", (job['id'],))
        try:
            code = source(job['name'])
        except (ValueError, OSError):
            code = None
        if code is None or digest(code) != job['sha']:
            state, detail = 'failed', 'installed check changed or missing'
        else:
            state, detail = dispatch(code)
        with db:
            db.execute('UPDATE jobs SET state=?, detail=?, updated=CURRENT_TIMESTAMP WHERE id=?',
                       (state, detail, job['id']))
        return lookup(db, job['id'])


def lookup(db, job_id):
    job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if not job:
        raise ValueError('unknown job')
    return job


def timer(action, folder):
    """Serialize operator intent with installation, independently of job activity."""
    import fcntl
    if folder != DEFAULT:
        raise ValueError('the timer only operates on the installed queue')
    paused = folder / 'paused'
    with (folder / 'timer.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == 'pause':
            paused.touch()
            command = 'disable'
        else:
            if (folder / 'review-hold').exists():
                raise ValueError('queue is on review hold')
            command = 'enable'
            subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
        subprocess.run(['systemctl', '--user', command, '--now', 'frame-queue.timer'], check=True)
        if action == 'resume':
            paused.unlink(missing_ok=True)
        (folder / 'activation-pending').unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=DEFAULT)
    commands = parser.add_subparsers(dest='action', required=True)
    add = commands.add_parser('enqueue')
    add.add_argument('check')
    add.add_argument('--issue', type=int, default=0)
    add.add_argument('--ref', required=True, help='stable commit or CI run identifier')
    for cmd in ('result', 'cancel'):
        commands.add_parser(cmd).add_argument('id', type=int)
    commands.add_parser('list').add_argument('--json', action='store_true')
    commands.add_parser('tick')
    commands.add_parser('pause')
    commands.add_parser('resume')
    args = parser.parse_args(argv)
    folder = args.state_dir
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action in ('pause', 'resume'):
        timer(args.action, folder)
        return 0
    with closing(sqlite3.connect(folder / 'jobs.sqlite')) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, issue INTEGER NOT NULL, ref TEXT NOT NULL,
            sha TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
            detail TEXT NOT NULL DEFAULT '', created TEXT DEFAULT CURRENT_TIMESTAMP,
            updated TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(name, issue, ref))""")
        if args.action == 'list':
            rows = db.execute('SELECT * FROM jobs ORDER BY id')
            if args.json:
                print(json.dumps([dict(row) for row in rows]))
            else:
                print('ID    STATE       ISSUE    CHECK / REF')
                for row in rows:
                    issue = f"#{row['issue']}" if row['issue'] else '-'
                    print(f"{row['id']:<6}{row['state']:<12}{issue:<9}{row['name']}  {row['ref']}")
                    if row['detail']:
                        print('      ' + ' '.join(row['detail'].split()))
            return 0
        if args.action == 'enqueue':
            if not 0 <= args.issue < 2**63 or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,128}', args.ref):
                raise ValueError('invalid issue or ref')
            job = enqueue(db, args)
        elif args.action == 'tick':
            job = tick(db, folder)
        else:
            if args.action == 'cancel':
                with db:
                    if not db.execute("""UPDATE jobs SET state='cancelled', updated=CURRENT_TIMESTAMP
                                         WHERE id=? AND state='queued'""", (args.id,)).rowcount:
                        raise ValueError('only queued jobs can be cancelled')
            job = lookup(db, args.id)
        print(json.dumps(dict(job) if job else None))
        if args.action == 'result':
            return {'passed': 0, 'failed': 1, 'cancelled': 1, 'queued': 2, 'running': 2}[job['state']]
        return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
