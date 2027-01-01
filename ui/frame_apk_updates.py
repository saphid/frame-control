"""Check installed APKs against enabled repositories, without guessing from filenames."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import threading
import time

from apk_sources import SourceError, fdroid, github, search, _web
import frame_android as android
import frame_android_data as transport
import frame_host

REMOTE = Path(android.ROOT) / 'frame/android/update-apk.py'
HEX = re.compile('[0-9a-f]{64}')
DAY = 86400
T3 = 'com.t3tools.t3code'


def remote(action, payload=None, stream=None):
    command = shlex.join(['python3', '-c', REMOTE.read_text(encoding='utf-8'), action, json.dumps(payload)])
    return json.loads(transport._stream(command, src=stream))


def signer_tool():
    found = shutil.which('apksigner')
    if found:
        return found
    for root in (os.getenv('ANDROID_HOME'), os.getenv('ANDROID_SDK_ROOT'),
                 Path.home()/'Android/Sdk', Path.home()/'Library/Android/sdk'):
        if root:
            for tool in sorted((Path(root)/'build-tools').glob('*/apksigner*'), reverse=True):
                if tool.name in ('apksigner', 'apksigner.bat') and os.access(tool, os.X_OK):
                    return str(tool)
    return None


def certificate(path):
    tool = signer_tool()
    if not tool:
        raise ValueError('Android SDK Build Tools needed to verify the publisher')
    sdk = str(android.LEPTON_API)
    result = subprocess.run([tool, 'verify', '--print-certs', '--min-sdk-version', sdk,
                             '--max-sdk-version', sdk, str(path)], capture_output=True, timeout=120,
                            encoding='utf-8', errors='replace')
    # Build Tools 37 labels signers by scheme. Source stamps do not identify the app signer.
    matches = re.findall(r'^(?:Signer #\d+|V\d+(?:\.\d+)? Signer:) certificate SHA-256 digest: ([0-9a-f]{64})\s*$',
                         result.stdout, re.M)
    if result.returncode or len(matches) != 1:
        raise ValueError('Could not verify a single APK signing certificate')
    return matches[0]


def github_versions(source, packages, problems):
    for entry in github._curated():
        repo = entry['repo']
        try:
            versions = github.details(source, repo)['versions']
        except SourceError:
            problems.append(repo)
            continue
        yield repo, versions
    if T3 in packages:
        # The main release list is mostly desktop nightlies, with a different APK.
        repo = 'pingdotgg/t3code'
        refs = github._api('/repos/' + repo + '/git/matching-refs/tags/android-beta-')
        codes = sorted({int(m[1]) for r in refs if isinstance(r, dict)
                        and (m := re.fullmatch(r'refs/tags/android-beta-(\d+)', str(r.get('ref'))))}, reverse=True)
        versions = []
        for code in dict.fromkeys(codes[:1] + [c for c in codes if c == packages[T3].get('code')]):
            tag = 'android-beta-' + str(code)
            release = github._api('/repos/' + repo + '/releases/tags/' + tag)
            if release.get('draft') is not False or release.get('tag_name') != tag:
                raise ValueError('Invalid beta release')
            for a in release.get('assets', []):
                name = a.get('name', '')
                if a.get('state') == 'uploaded' and re.fullmatch(r't3code-android-beta-[A-Za-z0-9.\-]+-' + str(code) + r'\.apk', name):
                    url = f'https://github.com/{repo}/releases/download/{tag}/{name}'
                    if a.get('browser_download_url') != url or not str(a.get('digest')).startswith('sha256:'):
                        raise ValueError('Invalid beta asset')
                    versions.append(dict(version=tag, version_code=code, size=a.get('size'),
                                         url=url, sha256=a['digest'][7:]))
        yield repo, versions


def catalogs(packages, problems):
    sources, errors = search.registry()
    problems.extend(s['name'] for s in errors)
    for module, source in sources:
        if not source.get('enabled') or source['id'] == 'fdroid-archive':
            continue
        try:
            if module is fdroid and source.get('fingerprint'):
                cached = fdroid._cached(source, frame_host.cache_dir('apk-sources', source['id'] + '.json'))
                apps = cached[0] if cached and not cached[2] else fdroid._load(source, force=True)[0]
                for pkg in packages.keys() & apps.keys():
                    yield source, pkg, apps[pkg]['versions']
            elif module is github:
                for repo, versions in github_versions(source, packages, problems):
                    yield source, repo, versions
        except (SourceError, ValueError, TypeError, KeyError, OSError):
            problems.append(source['name'])


def matches(packages, feeds):
    # Exact installed bytes establish the source even for old installs with no version code.
    by_size = {}
    for pkg, row in packages.items():
        by_size.setdefault(row['size'], set()).add(pkg)
    possible = set()
    for source, key, versions in feeds:
        if source['kind'] == 'fdroid':
            possible.add(key)
        else:
            for v in versions:
                possible.update(by_size.get(v.get('size'), ()))
    hashes = remote('fingerprint', sorted(possible)) if possible else {}
    found = {}
    for source, key, versions in feeds:
        for pkg in ([key] if source['kind'] == 'fdroid' else hashes):
            digest = hashes.get(pkg)
            if pkg not in packages or not HEX.fullmatch(str(digest)):
                continue
            old = next((v for v in versions if v.get('sha256') == digest), None)
            if not old:
                continue
            # Never promote an installed stable release into a testing channel.
            channel = [v for v in versions if v.get('channels') == old.get('channels')
                       and (old.get('prerelease') or not v.get('prerelease'))]
            if channel:
                found.setdefault(pkg, []).append((source, key, old, channel[0]))
    return found


def repo_signer(v):
    values = v.get('signers')
    if isinstance(values, list) and len(values) == 1 and HEX.fullmatch(str(values[0])):
        return values[0]
    return None


@contextlib.contextmanager
def acquire(source, key, version):
    digest = version['sha256']
    if not HEX.fullmatch(str(digest)):
        raise ValueError('Missing release checksum')
    if source['kind'] == 'fdroid':
        download = fdroid.download(source, key, version['version_code'])
    else:
        if not version['url'].startswith('https://github.com/' + key + '/releases/download/'):
            raise ValueError('Unexpected release URL')
        download = _web.apk(version['url'], github.HOSTS, digest, name='GitHub')
    path = download['apk']
    _web.claim(path)
    try:
        if transport._sha256(path) != digest:
            raise ValueError('Downloaded APK differs from the checked release')
        yield path
    finally:
        _web.release(path)


def verified_plan(row, source, key, old, new, path):
    info = android.apk_info(path)
    android.check_installable(info)
    if (info['package'] != row['package'] or not info.get('launchable') or info.get('repairable')
            or info.get('split') or info.get('split_required')):
        raise ValueError('Different package or needs a modified installation')
    old_code = old.get('version_code')
    if source['kind'] == 'fdroid' and repo_signer(old) and repo_signer(new):
        # Signed F-Droid v2 binds the signer and SHA-256 to each package version.
        same_signer = repo_signer(old) == repo_signer(new)
    else:
        with acquire(source, key, old) as installed:
            original = android.apk_info(installed)
            if original['package'] != row['package']:
                raise ValueError('Installed package mismatch')
            old_code = original['version_code']
            same_signer = certificate(installed) == certificate(path)
    if not same_signer:
        raise ValueError('Publisher certificate changed')
    code = info['version_code']
    if (type(code) is not int or type(old_code) is not int or code <= old_code
            or row.get('code') not in (None, old_code) or new.get('version_code') not in (None, code)):
        raise ValueError('No verified increase in Android version code')
    return dict(row, old=old['sha256'], new=new['sha256'], from_code=old_code, code=code,
                version=info['version'], bytes=os.path.getsize(path),
                launcher_text=Path(android.LAUNCHER).read_text(encoding='utf-8'))


def update_one(row, match, permitted):
    source, key, old, new = match
    pkg = row['package']
    result = dict(package=pkg, source=source['name'] if source['kind'] == 'fdroid' else key,
                  version=row.get('version'), installed=old['sha256'])
    if old['sha256'] == new.get('sha256'):
        return dict(result, status='current')
    if not HEX.fullmatch(str(new.get('sha256'))):
        return dict(result, status='manual', reason='No published checksum')
    if (type(old.get('version_code')) is int and type(new.get('version_code')) is int
            and new['version_code'] <= old['version_code']):
        return dict(result, status='current')
    if source['kind'] == 'fdroid' and repo_signer(old) and repo_signer(new):
        if repo_signer(old) != repo_signer(new):
            return dict(result, status='manual', reason='Publisher certificate changed')
    elif not signer_tool():
        return dict(result, status='manual', reason='Needs Android SDK Build Tools to check signatures')
    result.update(status='available', latest=new['version'], digest=new['sha256'])
    if not permitted(result):
        return result
    if 'lepton-steamlaunch-' + str(row['instance']) in android.running_instances(strict=True):
        return dict(result, status='busy')
    with acquire(source, key, new) as path:
        plan = verified_plan(row, source, key, old, new, path)
        with android._install_lock:
            _, active = search.resolve(source['id'])
            if (not active.get('enabled') or active.get('fingerprint') != source.get('fingerprint')
                    or active.get('url') != source.get('url')):
                raise SourceError('Source disabled or changed')
            if not permitted(result):
                return result
            if 'lepton-steamlaunch-' + str(row['instance']) in android.running_instances(strict=True):
                return dict(result, status='busy')
            android.check_headset_space(apk_bytes=plan['bytes'], target=android.APPS_DIR)
            with open(path, 'rb') as stream:
                remote('publish', plan, stream)
    return dict(result, status='updated', version=plan['version'], installed=plan['new'])


def check(permitted=lambda row: False, progress=lambda *args: None):
    progress('Reading installed apps', None)
    rows = remote('inventory')
    eligible = {r['package']: r for r in rows if 'reason' not in r}
    problems = []
    progress('Checking enabled sources', None)
    feeds = list(catalogs(eligible, problems)) if eligible else []
    found = matches(eligible, feeds)
    results = []
    for index, row in enumerate(rows):
        pkg = row['package']
        progress('Checking ' + pkg, int(100 * index / len(rows)))
        matches_for_app = found.get(pkg, [])
        try:
            if row.get('pending'):
                result = dict(package=pkg, status='unfinished', reason='Finish an interrupted update.')
                if permitted(dict(package=pkg, recovery=True)):
                    remote('publish', dict(row, recover=True))
                    result = dict(package=pkg, status='recovered', reason='Recovered. Check again for the latest version.')
            elif len(matches_for_app) == 1:
                result = update_one(row, matches_for_app[0], permitted)
            else:
                reason = ('Multiple matching sources' if matches_for_app else
                          'Source unavailable' if problems else 'No exact match in enabled sources')
                result = dict(package=pkg, status='manual', reason=row.get('reason') or reason)
        except (ValueError, OSError, KeyError, TypeError, SourceError, android.FrameError, subprocess.SubprocessError) as e:
            result = dict(package=pkg, status='error', reason=str(e)[:250])
        results.append(result)
    return dict(rows=results, checked=int(time.time()), problems=problems)


class UpdatePolicy:
    """Private settings and last result for one headset on this computer."""

    def __init__(self):
        self.lock = threading.RLock()
        self.scheduled = {}

    def path(self, device):
        key = hashlib.sha256(device.encode()).hexdigest()
        return frame_host.data_dir('android-updates', key + '.json')

    def state(self, device):
        with self.lock:
            try:
                saved = json.loads(self.path(device).read_text(encoding='utf-8'))
                if (isinstance(saved, dict) and isinstance(saved.get('rows'), list)
                        and isinstance(saved.get('exclude'), list) and type(saved.get('checked')) is int
                        and isinstance(saved.get('enabled'), bool)):
                    return saved
            except (OSError, ValueError):
                pass
            return dict(enabled=False, exclude=[], checked=0, rows=[], problems=[])

    def settings(self, device, enabled, package=None):
        if type(enabled) is not bool:
            raise ValueError('Choose whether to install updates automatically')
        with self.lock:
            state = self.state(device)
            if package is None:
                state['enabled'] = enabled
            else:
                if not isinstance(package, str) or not android.PKG_RE.fullmatch(package):
                    raise ValueError('Invalid Android package')
                exclude = set(state['exclude'])
                if enabled:
                    exclude.discard(package)
                else:
                    exclude.add(package)
                state['exclude'] = sorted(exclude)
            fdroid._write(self.path(device), state)
            return state

    def due(self, device, apps=None):
        with self.lock:
            now = time.time()
            if now - self.scheduled.get(device, 0) < 60:
                return False
            state = self.state(device)
            if not state['enabled']:
                return False
            waiting = {r['package'] for r in state['rows'] if r['status'] == 'busy'}
            closed = any(a['package'] in waiting and not a.get('running') for a in apps or [])
            if not closed and now - state['checked'] < DAY:
                return False
            self.scheduled[device] = now
            return True

    def run(self, device, action, report, package=None, digest=None):
        def allowed(row):
            if action == 'automatic':
                settings = self.state(device)
                return settings['enabled'] and row['package'] not in settings['exclude']
            if action == 'recover':
                return row['package'] == package and row.get('recovery')
            return action == 'install' and row['package'] == package and row.get('digest') == digest

        if action == 'automatic' and not self.state(device)['enabled']:
            return {'message': 'Automatic updates are off'}
        review = check(allowed, report)
        with self.lock:
            state = self.state(device)
            state.update(review)
            fdroid._write(self.path(device), state)
        rows = state['rows']
        message = 'Android apps checked'
        if action in ('install', 'recover'):
            row = next((r for r in rows if r['package'] == package), {})
            message = {'updated': 'App updated', 'busy': 'Close the app to update it', 'recovered': 'Update recovered',
                       'current': 'Already up to date'}.get(row.get('status'))
            if not message:
                raise SourceError(row.get('reason') or 'Release changed. Check updates again.')
        elif action == 'automatic':
            message = f"Updated {sum(r['status'] == 'updated' for r in rows)} Android apps"
        return dict(message=message, updates=state)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Install verified upgrades for idle apps')
    parser.add_argument('--exclude', action='append', default=[], metavar='PACKAGE')
    args = parser.parse_args()
    print(json.dumps(check(lambda row: args.apply and row['package'] not in args.exclude), indent=2))
