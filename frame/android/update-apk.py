"""Frame-side helpers for verified, single-APK upgrades. Run over SSH by frame_apk_updates."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path.home() / 'Applications' / 'Android'
PACKAGE = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+')
# Older Frame Control launchers have no launch lock. Migrate only known, unedited copies.
LEGACY = {
    '1b871fda337dbc51b1de6a256dcc7bd74c906e9171d132efe00c7ff095f785f7',
    '4eafb9a6e9e91a3e7b30d0423a1ae622361c7422cd288d73a437e8aac7d1eca4',
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def regular(path):
    require(not path.is_symlink() and path.is_file(), 'Missing or linked ' + path.name)
    return path


def sha(path):
    h = hashlib.sha256()
    with regular(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def identify(app):
    require(PACKAGE.fullmatch(app.name) and app.resolve() == app, 'Invalid app folder')
    for marker in ('.frame-update-backup', 'update-recovery.json'):
        require(not os.path.lexists(app / marker), 'Frame Control recovery pending')
    require(not any(app.glob('.install-*')), 'Install in progress')
    meta = json.loads(regular(app / 'meta.json').read_text())
    require(meta['package'] == app.name, 'Package identity changed')
    for key in ('instance', 'shortcut'):
        value = int(regular(app / (key + '.id')).read_text())
        require(value > 0 and value == int(meta[key]), 'Changed ' + key)
    require(not meta.get('patched'), 'Modified APK')
    require(not meta.get('game_data') and not meta.get('obb'), 'Separate game data')
    data = Path.home() / '.local/share/Steam/steamapps/compatdata' / str(int(meta['instance']))
    obb = data / 'external/Android/obb' / app.name
    # Lepton links /sdcard/Android/obb/<package> to its app mount. Older
    # imports have no marker, so check both layers of that mount.
    if os.path.lexists(obb):
        require(obb.is_symlink() and os.readlink(obb).startswith('/data/app/'), 'Separate game data')
    for folder in (app, data / 'baked/app_overlay'):
        if os.path.lexists(folder):
            require(folder.resolve() == folder and not os.path.lexists(folder / 'obb')
                    and not any(name.lower().endswith('.obb') for name in os.listdir(folder)), 'Separate game data')
    require(not (app / '.frame-has-obb').exists(), 'Separate game data')
    return meta


def inventory():
    rows = []
    if ROOT.resolve() != ROOT or not ROOT.is_dir():
        return rows
    for app in sorted(ROOT.iterdir()):
        if not PACKAGE.fullmatch(app.name) or app.name.startswith('.') or not app.is_dir():
            continue
        try:
            meta = identify(app)
            apk = regular(app / 'app.apk')
            rows.append(dict(package=app.name, instance=meta['instance'], shortcut=meta['shortcut'],
                             code=meta.get('version_code'), version=meta.get('version'), size=apk.stat().st_size,
                             launcher=sha(app / 'launch.sh'), pending=(app / '.fc-updates/pending.json').is_file()))
        except (OSError, ValueError, TypeError, KeyError) as e:
            rows.append(dict(package=app.name, reason=str(e)))
    return rows


def fingerprint(packages):
    hashes = {}
    for package in packages:
        require(PACKAGE.fullmatch(package), 'Invalid package')
        app = ROOT / package
        try:
            identify(app)
            hashes[package] = sha(app / 'app.apk')
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return hashes


def write(path, content, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(content)
            os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def save(path, value):
    write(path, json.dumps(value, indent=1).encode())


def stopped(meta):
    running = subprocess.check_output(['podman', 'ps', '--format', '{{.Names}}'], text=True, timeout=15)
    return 'lepton-steamlaunch-' + str(int(meta['instance'])) not in running.splitlines()


def publish(plan, stream):
    package = plan['package']
    require(PACKAGE.fullmatch(package), 'Invalid package')
    app = ROOT / package
    meta = identify(app)
    require(stopped(meta), 'App running')
    store = app / '.fc-updates'
    require(not store.is_symlink(), 'Unexpected staging link')
    store.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=store, delete=False) as f:
        try:
            if not plan.get('recover'):
                size = plan['bytes']
                while size:
                    data = stream.read(min(1024 * 1024, size))
                    require(data, 'Incomplete APK transfer')
                    f.write(data)
                    size -= len(data)
                f.flush()
                os.fsync(f.fileno())
                require(sha(Path(f.name)) == plan['new'], 'Transferred APK checksum mismatch')
            fd = os.open(app, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                require(os.path.samestat(os.fstat(fd), app.stat()), 'Installation changed')
                return commit(app, plan, store, Path(f.name))
            finally:
                os.close(fd)
        finally:
            Path(f.name).unlink(missing_ok=True)


def commit(app, plan, store, incoming):
    meta = identify(app)
    require(all(meta[k] == plan[k] for k in ('instance', 'shortcut')), 'Installation changed')
    launcher = regular(app / 'launch.sh')
    require(sha(launcher) == plan['launcher'], 'Launcher changed')
    # Hold the lock only for publication, never for the network transfer.
    lock = os.open(app / 'launch.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, 'r+b') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('App running')
        require(stopped(meta), 'App running')
        apk, record, journal = app / 'app.apk', app / 'meta.json', store / 'pending.json'
        current = sha(apk)
        if plan.get('recover'):
            data = json.loads(regular(journal).read_text())
            require(current in (data['old'], data['new']), 'Unexpected APK during recovery')
            if current == data['new']:
                meta.update(version=data['version'], version_code=data['code'], installed=data['installed'])
                save(record, meta)
            journal.unlink()
            return 'recovered'
        require(not journal.exists() and current == plan['old'], 'Installation changed since review')
        require(plan['code'] > plan['from_code'] and meta.get('version_code') in (None, plan['from_code']),
                'Version changed since review')
        if plan['launcher'] in LEGACY:
            write(store / 'previous.sh', launcher.read_bytes(), 0o700)
            write(launcher, plan['launcher_text'].encode(), 0o755)
        else:
            require('launch.lock' in launcher.read_text(), 'Reinstall with a current launcher first')
        previous = store / 'previous.apk'
        previous.unlink(missing_ok=True)
        os.link(apk, previous)
        save(store / 'previous.json', meta)
        installed = time.strftime('%Y-%m-%dT%H:%M:%S')
        save(journal, dict(old=current, new=plan['new'], version=plan['version'], code=plan['code'], installed=installed))
        incoming.chmod(0o644)
        os.replace(incoming, apk)
        meta.update(version=plan['version'], version_code=plan['code'], installed=installed)
        save(record, meta)
        journal.unlink()
        return 'updated'


if __name__ == '__main__':
    os.umask(0o077)
    action, payload = sys.argv[1], json.loads(sys.argv[2])
    try:
        if action == 'inventory':
            result = inventory()
        elif action == 'fingerprint':
            result = fingerprint(payload)
        elif action == 'publish':
            result = publish(payload, sys.stdin.buffer)
        else:
            raise ValueError('Unknown update action')
        print(json.dumps(result))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
