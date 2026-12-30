"""Explicit in-place updates of imported, single-APK Lepton folders."""
import base64
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import threading
import time
import zlib

from apk_sources import fdroid, search
import frame_android
import frame_existing as existing
from frame_existing import ConflictError

_plans = {}
_lock = threading.Lock()
CHANGED = "The headset, account or app changed. Refresh status and check again."
UNVERIFIED = "Can't verify this APK and its signing certificate in F-Droid. Use its original installer."


def clear_plans():
    with _lock:
        _plans.clear()


# Shortcut paths are only inspected for ownership. Pin the package directory
# before staging, then check the live Steam state and the original bytes at publish.
_REMOTE = existing.REMOTE_IDENTITY + r'''
import fcntl, stat, sys, tempfile

def require(ok):
    if not ok:
        sys.exit("The app or headset changed, or the app is running. Close it and check again.")

def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def stamp(path):
    s = os.lstat(path)
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == os.getuid())
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_mode]

def state():
    require(_headset_id() == headset and os.getcwd() == folder and os.path.realpath(folder) == folder)
    require(not any(os.path.lexists(p) for p in ("meta.json", "update-recovery.json", ".frame-update-backup")))
    require([p for p in os.listdir() if p.lower().endswith(".apk")] == ["app.apk"])
    return {p: stamp(p) if os.path.lexists(p) else None for p in ("app.apk", "launch.sh", "instance.id")}

def literal_path(path):
    for prefix in ("~", "$HOME", "${HOME}"):
        if path == prefix or path.startswith(prefix + "/"):
            return HOME + path[len(prefix):]
    return path

def shortcut_arguments(sc):
    # Classify whole words first. Only an actual '--' ends option parsing,
    # never the value of an option such as '--label=--'.
    positional = False
    for field in (sc["exe"], sc["launch_options"]):
        words = shlex.shlex(field, posix=True, punctuation_chars=True)
        words.whitespace_split = True
        words.commenters = ""
        for word in words:
            if not positional and word == "--":
                positional = True
                continue
            if not word:
                continue
            if not positional and re.match(r"^[\w-]+=", word):
                # The complete token can itself be a file, even when the
                # option value names a different file. Inspect both if present.
                value = word.partition("=")[2]
                if re.match(r"^[A-Za-z][\w+.-]*://", value):
                    yield word, "option"
                    continue
                yield word, "attached"
                if value:
                    yield value, "argument"
            elif re.match(r"^[A-Za-z][\w+.-]*://", word) or (not positional and re.fullmatch(r"--?[\w-]+", word)):
                yield word, "option"
            else:
                yield word, "argument"

def shortcut_paths(sc):
    for arg, kind in shortcut_arguments(sc):
        expanded = literal_path(arg)
        # Tokenization has removed the quotes. A home prefix may instead
        # name a literal entry in StartDir, even a file named just "~".
        if expanded != arg:
            yield arg, "literal"
        yield expanded, kind

def check_shortcut_paths(sc, files):
    # A link can change names or targets without a VDF change. Resolve every
    # literal file on the headset, including bare names relative to StartDir.
    start = literal_path(_unquote_steam_field(sc["start_dir"]))
    base = None
    try:
        for path, kind in shortcut_paths(sc):
            if not os.path.isabs(path):
                if not os.path.isabs(start):
                    if kind == "option":
                        continue
                    raise ValueError
                # Pin the directory before treating a missing bare word as
                # an option. Let the filesystem traverse links and '..'.
                if base is None:
                    base = os.open(start, os.O_RDONLY | os.O_DIRECTORY)
            if kind != "argument" or ("/" not in path and path not in files):
                # A possible literal or option need not exist. A dangling
                # symlink has an entry, so its failed stat must still block.
                try:
                    os.lstat(path, dir_fd=base)
                except FileNotFoundError:
                    if kind == "argument" and re.search(r"""(?:^|[\s"'=])(?:launch\.sh|app\.apk)(?:$|[\s"';&|()<>])""", path):
                        raise ValueError  # ambiguous embedded command
                    continue
            st = os.stat(path, dir_fd=base)
            if stat.S_ISDIR(st.st_mode) and not os.path.samestat(st, os.stat(folder)):
                continue
            if not stat.S_ISREG(st.st_mode):
                raise ValueError
            for name in ("launch.sh", "app.apk"):
                if files[name] and [st.st_dev, st.st_ino] == files[name][:2]:
                    sys.exit("This folder also belongs to another Steam account. Use its original installer.")
        if base is not None and not os.path.samefile(start, base):
            raise ValueError
    except (OSError, ValueError):
        sys.exit("Can't verify another Steam account's launcher. Use the app's original installer.")
    finally:
        if base is not None:
            os.close(base)

def linked_launcher(cef, shortcuts):
    if shortcut_id is None:
        return []
    # Shortcut text can stay identical while a parent link changes. Check
    # both Steam's live view and its saved shortcut when they supply an Exe.
    starts = []
    for rows in (cef["shortcuts"], shortcuts.get(cef["active_account"], [])):
        for sc in rows:
            if str(sc.get("appid")) != str(shortcut_id) or not sc.get("exe"):
                continue
            exe = literal_path(_unquote_steam_field(sc["exe"]))
            start = literal_path(_unquote_steam_field(sc.get("start_dir")))
            if start:
                require(os.path.isabs(start))
                st = os.stat(start)
                require(stat.S_ISDIR(st.st_mode))
                starts.append([st.st_dev, st.st_ino])
            else:
                starts.append(None)
            path = os.path.join(start, exe)
            require(os.path.isabs(path) and os.path.samefile(path, "launch.sh"))
    require(starts)
    return starts

def verify():
    before = state()
    sha = digest("app.apk")
    if instance:
        running = subprocess.run(["podman", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=5)
        require(not running.returncode and "lepton-steamlaunch-" + instance not in running.stdout.split())
    cef = _cef_probe()
    accounts, shortcuts, errors = _read_vdf_accounts(strict=True)
    if errors:
        sys.exit("Can't verify all Steam shortcuts. Use the app's original installer.")
    require(hashlib.sha256(json.dumps([cef, accounts, shortcuts], sort_keys=True).encode()).hexdigest() == steam)
    for account, rows in shortcuts.items():
        if account != cef["active_account"]:
            for sc in rows:
                check_shortcut_paths(sc, before)
    starts = linked_launcher(cef, shortcuts)
    require(before == state())
    return [before, sha, starts]

def apply():
    if shutil.disk_usage(".").free < required:
        sys.exit("Free up space on the headset, then check again.")
    with tempfile.NamedTemporaryFile(dir=".", prefix=".update-", delete=False) as staged:
        path = os.path.basename(staged.name)
        try:
            shutil.copyfileobj(sys.stdin.buffer, staged, 1024 * 1024)
            staged.flush()
            os.fsync(staged.fileno())
            os.fchmod(staged.fileno(), expected[0]["app.apk"][-1] & 0o666)
            uploaded = stamp(path)
            require(os.path.samefile(path, staged.fileno()) and digest(path) == replacement)
            require(verify() == expected and stamp(path) == uploaded)
            # Never overwrite an existing backup. The original stays live until rename.
            os.link("app.apk", backup, follow_symlinks=False)
            try:
                os.replace(path, "app.apk")
            except OSError:
                if os.path.samefile(backup, "app.apk"):
                    os.unlink(backup)
                raise
        finally:
            if os.path.lexists(path) and os.path.samefile(path, staged.fileno()):
                os.unlink(path)

def run():
    require(PKG_RE.fullmatch(package) and _headset_id() == headset)
    os.chdir(folder)
    lock = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if replacement:
        require(state() == expected[0])
        apply()
        print("updated")
    else:
        print(json.dumps(verify()))

folder = os.path.join(ANDROID_DIR, package)
try:
    run()
except (OSError, subprocess.TimeoutExpired):
    sys.exit("Can't read or update the APK. Check free space and refresh status.")
'''


def _remote(target, plan=None, stream=None):
    params = dict(target, expected=plan and plan['file'], replacement=plan and plan['sha256'],
                  backup=plan and plan['backup'])
    if stream is not None:
        params['required'] = frame_android.headset_space_required(os.fstat(stream.fileno()).st_size)
    script = ''.join(f'{key} = {value!r}\n' for key, value in params.items()) + _REMOTE
    # Keep stdin free for the APK and the quoted Windows command line short.
    code = base64.b64encode(zlib.compress(script.encode('utf-8'), 9)).decode('ascii')
    loader = f"import base64,zlib;exec(zlib.decompress(base64.b64decode('{code}')))"
    cmd = shlex.join(['python3', '-I', '-c', loader])
    if stream is None:
        return json.loads(frame_android.ssh(cmd, timeout=120))
    try:
        if frame_android.ssh(cmd, timeout=600, stdin=stream).strip() == 'updated':
            return
    except frame_android.FrameError as exc:
        raise ConflictError(f"{exc} Refresh status before trying again.") from exc
    raise ConflictError("Couldn't confirm the update. Refresh status before trying again.")


def _uses_folder(sc, folder, probe):
    check = existing._shortcut_check_lookup(probe['shortcut_checks'], sc)
    home, aliases = probe['home'], probe['home_aliases']
    if existing._shortcut_in_dir(sc, check, folder, home=home, home_aliases=aliases):
        return True

    # Reject direct references here. Only the headset can verify the file
    # identities of arbitrary argument paths, including symlinks.
    def normalize(path):
        path = path.replace('${HOME}/', '~/').replace('$HOME/', '~/')
        return existing._normalize_probe_path(path, home=home, home_aliases=aliases)

    start = normalize(check.get('resolved_start_dir') or existing._normalize_shortcut_start_dir(sc['start_dir']))
    if start == folder or start.startswith(folder + '/'):
        return True
    command = sc['exe'] + ' ' + sc['launch_options']
    return f"/Applications/Android/{posixpath.basename(folder)}/" in command


def _live(item_id, headset, device):
    probe = existing.probe_frame()
    if not existing._valid_headset_id(headset) or probe.get('headset_id') != headset:
        raise ConflictError(CHANGED)
    saved = existing.saved_items_for(headset, device)
    item = next((x for x in existing.reconcile_items(saved, probe) if x['id'] == item_id), None)
    if not item or item['kind'] not in ('android_shortcut', 'android_unlinked'):
        raise ConflictError("Use the app's original installer to check for updates.")
    package, code = item.get('package'), item.get('version_code')
    report = existing.analyze_probe(probe)
    candidate = next((c for c in report['candidates'] if c['id'] == item_id), None)
    if not item.get('can_check_update') or not existing._candidate_identity_matches(item, candidate):
        raise ConflictError(CHANGED)
    if report['steam_account_state'] != 'active' or probe.get('vdf_errors'):
        raise ConflictError("Open Steam on the headset to confirm the active account and check again.")
    # An unlinked folder on this account can still belong to another Steam account.
    folder = f"{probe['home']}/Applications/Android/{package}"
    for account, shortcuts in probe['vdf_shortcuts'].items():
        if account != report['steam_account'] and any(_uses_folder(sc, folder, probe) for sc in shortcuts):
            raise ConflictError("This folder also belongs to another Steam account. Use its original installer.")
    steam = [probe['cef'], probe['steam_accounts'], probe['vdf_shortcuts']]
    return dict(package=package, headset=headset, instance=item.get('compat_id'),
                shortcut_id=item['launcher'].get('appid'),
                steam=hashlib.sha256(json.dumps(steam, sort_keys=True).encode()).hexdigest()), code


def _source():
    module, source = search.resolve('fdroid')
    if module is not fdroid or not source.get('builtin') or not source.get('enabled'):
        raise ConflictError("Enable F-Droid in Sources to check for updates.")
    return source


def _select(package, code, sha):
    versions = fdroid.update_versions(_source(), package, before_fetch=_source)
    _source()  # Do not offer an update if the source was disabled during lookup.
    if not versions or any(type(v.get('version_code')) is not int for v in versions):
        raise ConflictError(UNVERIFIED)
    latest = max(v['version_code'] for v in versions)
    current = [v for v in versions if v['version_code'] == code and v.get('sha256') == sha]
    choices = [v for v in versions if v['version_code'] == latest]
    if (len(current) != 1 or len(choices) != 1 or not isinstance(current[0].get('signer'), str)
            or not re.fullmatch('[a-f0-9]{64}', current[0]['signer'])
            or current[0]['signer'] != choices[0].get('signer')
            or not isinstance(choices[0].get('sha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', choices[0]['sha256'])):
        raise ConflictError(UNVERIFIED)
    return choices[0]


def check(item_id, headset, device):
    target, code = _live(item_id, headset, device)
    state = _remote(target)
    version = _select(target['package'], code, state[1])
    latest = version['version_code']
    if latest <= code:
        return {'message': f'No newer compatible version on F-Droid (installed code {code}).'}
    token = secrets.token_urlsafe(24)
    with _lock:
        if len(_plans) >= 16:
            _plans.pop(next(iter(_plans)))
        _plans[token] = dict(created=time.monotonic(), device=device, id=item_id, target=target, file=state,
                             current=code, available=latest, sha256=version['sha256'],
                             backup=f'app.apk.{code}-{secrets.token_hex(4)}.bak')
    return dict(token=token, package=target['package'], current=code, available=latest,
                version=existing._clean_text(version.get('version'), 64), message='F-Droid has a newer version.')


def apply(item_id, headset, device, token):
    with _lock:
        plan = _plans.pop(token, None) if isinstance(token, str) else None
    if (not plan or plan['id'] != item_id or plan['device'] != device or plan['target']['headset'] != headset
            or time.monotonic() - plan['created'] > existing.SCAN_TTL):
        raise ConflictError("This update check expired. Check again.")
    target, code = _live(item_id, headset, device)
    if target != plan['target'] or code != plan['current'] or _remote(target) != plan['file']:
        raise ConflictError(CHANGED)
    version = _select(target['package'], code, plan['file'][1])
    if version['version_code'] != plan['available'] or version['sha256'] != plan['sha256']:
        raise ConflictError(CHANGED)
    fetched = fdroid.download_version(_source(), version, before_fetch=_source)
    if not fetched.get('verified') or fetched.get('sha256') != plan['sha256']:
        raise ConflictError(UNVERIFIED)
    info = frame_android.apk_info(fetched['apk'])
    if info['package'] != target['package'] or info.get('version_code') != plan['available']:
        raise ConflictError(UNVERIFIED)
    frame_android.check_installable(info)
    with frame_android._install_lock, existing._store_lock:
        if _live(item_id, headset, device) != (target, code):
            raise ConflictError(CHANGED)
        _source()  # It may have been disabled during the download or verification.
        with open(fetched['apk'], 'rb') as stream:
            _remote(target, plan, stream)
    return {'message': f"Updated app.apk. The previous file is saved as {plan['backup']}."}
