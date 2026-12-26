"""Delete an imported app from the Steam Frame (docs/import-existing.md).

frame_existing.py only ever reads the Frame. This module is the one place that deletes something
Frame Control didn't install, so it works in two steps:

  preview(id)        says exactly what would go: files, Steam shortcut, saves and app data
  delete(id, token)  looks again, and deletes only if everything is still what was shown

It refuses whenever it isn't clear that the files belong to this app alone.
Python stdlib only.
"""
import hashlib
import json
import posixpath
import re
import shlex

import frame_android
import frame_existing
from frame_android import FrameError
from frame_existing import ConflictError, NotFoundError

TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
STEAM_APPS = ".local/share/Steam/steamapps"
MAX_NAMES = 12  # names of a folder's contents shown before deleting it
FIRST_SHORTCUT_ID = 1 << 31  # shortcut and Lepton instance IDs start here; real Steam apps sit far below


# ---- Which files belong to the app ------------------------------------------

def _inside(path, folder):
    return bool(path and folder) and path.startswith(folder.rstrip("/") + "/")


def _app_key(name):
    return ''.join(char for char in name.casefold() if char.isalnum())


def _split(text):
    try:
        return shlex.split(text)
    except ValueError:
        raise ConflictError("Frame Control can't tell what this launcher opens.") from None


def _names_something(args):
    """True when a program is told what to open, not only how to run."""
    while args:
        option = args.pop(0)
        if option in ('-w', '-h') and args and args[0].isdigit():
            args.pop(0)
        elif option not in ('-windowed', '-fullscreen', '--fullscreen', '--windowed'):
            return True
    return False


def _opens_something_else(shortcut, check, *, flatpak_id=None):
    """True when the shortcut hands its program something to open.

    A game started through Heroic, RetroArch or a browser is such a shortcut: the program it runs
    isn't the game, so deleting that program would take away far more than the user asked for.
    """
    exe = frame_existing._normalize_shortcut_exe(shortcut.get("exe"))
    words = [exe] if exe == check.get('token') else _split(exe)
    if words[:1] != [check.get('token')]:
        return True
    args = words[1:]
    options = _split(shortcut.get("launch_options") or "")
    if "%command%" in options:
        if any(arg not in ('MANGOHUD=1', 'MANGOHUD=0') for arg in options[:options.index('%command%')]):
            return True
        options = options[options.index("%command%") + 1:]
    args += options
    if flatpak_id:
        return posixpath.basename(words[0]) != 'flatpak' or args != ['run', flatpak_id]
    return _names_something(args)


class _Frame:
    """One probe of the Frame, with the lookups a deletion needs."""

    def __init__(self, probe):
        self.probe = probe
        self.home = probe.get("home") or ""
        self.aliases = tuple(a for a in probe.get("home_aliases") or [] if isinstance(a, str) and a)
        account, state, _, _ = frame_existing._determine_steam_account(probe)
        active, other, invalid, duplicates = frame_existing._collect_live_shortcuts(probe, account, state)
        if probe.get('vdf_errors'):
            acct, error = next(iter(probe['vdf_errors'].items()))
            raise ConflictError(f"Can't check Steam shortcuts.vdf for {acct}: {error}.")
        if probe.get('inventory_errors'):
            raise ConflictError(f"Can't check all {probe['inventory_errors'][0]}. Check them on the Frame first.")
        cef = probe.get('cef') or {}
        if invalid or duplicates or cef.get('incomplete') or (cef.get('running') and state != 'active'):
            raise ConflictError("Can't verify all Steam shortcuts. Check them in Steam first.")
        live = {row['appid']: row for row in cef.get('shortcuts') or []}
        if cef.get('running'):
            for row in probe['vdf_shortcuts'].get(account, []):
                current = live.get(row['appid'])
                if not current or any((row.get(key) or '') != (current.get(key) or '')
                                      for key in ('exe', 'start_dir', 'launch_options', 'name')):
                    raise ConflictError('Steam shortcuts changed. Wait for Steam to sync, then try again.')
        self.active, self.shortcuts = active, active + other
        self.steam_ready = bool((probe.get("cef") or {}).get("running")) and state == "active"

    def rows(self, key):
        return [r for r in self.probe.get(key) or [] if isinstance(r, dict)]

    def check(self, shortcut):
        return frame_existing._shortcut_check_lookup(self.probe.get("shortcut_checks"), shortcut)

    def exe(self, shortcut):
        return frame_existing._shortcut_resolved_exe_path(
            shortcut, self.check(shortcut), home=self.home, home_aliases=self.aliases)

    def declared_start_dir(self, shortcut):
        return frame_existing._normalize_probe_path(
            frame_existing._normalize_shortcut_start_dir(shortcut.get("start_dir")),
            home=self.home, home_aliases=self.aliases)

    def show(self, path):
        return "~/" + posixpath.relpath(path, self.home) if _inside(path, self.home) else path

    def refuse_if_shared(self, path, own, desktop_file=None):
        """Refuse to delete a path that something other than this app also needs."""
        def uses(other):
            return other == path or _inside(other, path)

        for sc in self.shortcuts:
            if sc is own:
                continue
            options = sc['exe'] + ' ' + sc['launch_options']
            if (uses(self.exe(sc)) or uses(self.declared_start_dir(sc)) or uses(self.check(sc).get('resolved_start_dir'))
                    or any(uses(arg) for arg in sc['argument_paths'])
                    or path in options or self.show(path) in options):
                raise ConflictError(f"{sc['name']} in Steam also uses {self.show(path)}, "
                                    "so Frame Control won't delete it.")
        for entry in self.rows('desktop_dependencies'):
            if entry['file'] == desktop_file:
                continue
            if (uses(entry['resolved_exe']) or any(uses(arg) for arg in entry['paths'])
                    or path in entry['exec'] or self.show(path) in entry['exec']):
                raise ConflictError(f"{entry.get('name')} also uses {self.show(path)}, "
                                    "so Frame Control won't delete it.")
        for app in self.rows('devkit'):
            if uses(app.get('target_resolved')) or any(uses(arg) for arg in app['argument_paths']):
                raise ConflictError(f"{app['name']} in Devkit also uses {self.show(path)}.")
        for app in self.rows('managed_android') + self.rows('devkit'):
            if uses(app.get("path")) or _inside(path, app.get("path")):
                raise ConflictError(f"{self.show(path)} belongs to an app Frame Control installed. "
                                    "Remove that app instead.")


def _program_target(frame, check, own=None, desktop=None):
    """The files to delete for an app that is known only by the program it starts."""
    exe = check.get('resolved') or ''
    start_dir = frame_existing._normalize_shortcut_start_dir(own['start_dir']) if own else ''
    declared = check.get('token') or ''
    if declared.startswith('~/'):
        declared = frame.home + declared[1:]
    if declared != exe or (start_dir and start_dir != check.get('resolved_start_dir')):
        raise ConflictError("The program or its working folder may be a link. Check it on the Frame.")
    desktop_file = desktop['file'] if desktop else None
    if not _inside(exe, frame.home):
        raise ConflictError("It starts a program outside the home folder, such as a system app or one on a "
                            "memory card. Frame Control only deletes apps in the home folder.")
    if exe.lower().endswith(".appimage"):
        frame.refuse_if_shared(exe, own, desktop_file)
        return {"path": exe, "type": "file"}
    folder = posixpath.dirname(exe)
    parts = posixpath.relpath(folder, frame.home).split('/')
    if len(parts) >= 2 and parts[0] in ('Games', 'Apps', 'Applications', 'SideQuestApps'):
        root = posixpath.join(frame.home, *parts[:2])
        keys = {_app_key((own or desktop)['name'])}
        if desktop_file:
            keys.add(_app_key(posixpath.splitext(desktop_file)[0]))
        if (not parts[1].startswith('.') and _app_key(parts[1]) in keys and _app_key(parts[1])
                and parts[:2] != ['Applications', 'Android']
                and (len(parts) == 2 or (start_dir == root and parts[2:] in (['bin'], ['bin', 'x64'], ['bin', 'x86'])))):
            frame.refuse_if_shared(root, own, desktop_file)
            return {'path': root, 'type': 'dir', 'program': exe}
    raise ConflictError(f"Its files are in {frame.show(folder)}, which can hold other things too. "
                        "Frame Control can't verify this app's folder. Delete it on the Frame instead.")


def _data_paths(frame, own, instance, folder, item):
    """Where Steam and Lepton keep this app's saves, unless another app shares the same ID."""
    android = item['kind'] in ('android_shortcut', 'android_unlinked')
    if android and (not instance or str(instance) != item.get('compat_id')):
        return []
    appid = instance if android else (own or {}).get('appid')
    if not appid or not FIRST_SHORTCUT_ID <= appid < 1 << 32 or not frame.probe.get('containers_checked'):
        return []
    taken = {sc["appid"] for sc in frame.shortcuts if sc is not own}
    if None in frame.probe['profile_claims'] or frame.probe['opaque_launchers']:
        return []
    taken.update(frame.probe['profile_claims'])
    taken.update(int(app['compat_id']) for app in frame.rows('lepton_compat'))
    taken.update(game.get('shortcut') for game in frame.rows('devkit'))
    for app in frame.rows("managed_android"):
        if not app.get('launcher_instance') or app['launcher_instance'] != app.get('instance'):
            return []
        taken |= {app.get("instance"), app.get("shortcut")}
    for app in frame.rows('unmanaged_android'):
        if app.get('path') != folder:
            if app.get('unknown_instance'):
                return []
            taken.add(app.get('instance'))
    for shortcut in frame.shortcuts:
        hint = frame.check(shortcut).get('script_hint') or {}
        if hint.get('unknown_instance'):
            return []
        if shortcut is not own:
            taken.add(hint.get('instance'))
    if appid in taken or f'lepton-steamlaunch-{appid}' in frame.probe['running_containers']:
        return []
    paths = []
    kinds = ('compatdata',) if android else ('compatdata', 'shadercache')
    for kind in kinds:
        path = f'{frame.home}/{STEAM_APPS}/{kind}/{appid}'
        try:
            frame.refuse_if_shared(path, own)
        except ConflictError:
            continue
        if any(f'{kind}/{appid}' in sc['launch_options'] or 'STEAM_COMPAT_DATA_PATH' in sc['launch_options']
               for sc in frame.shortcuts if sc is not own):
            continue
        paths.append(path)
    return paths


def _find(item, frame):
    """Decide what deleting this imported app means, or raise ConflictError with the reason not to."""
    name, kind, launcher = item["name"], item["kind"], item.get("launcher") or {}
    if item.get("status") not in ("ready", "reference_only"):
        raise ConflictError(item.get("status_detail") or f"Frame Control can't confirm {name} on this Frame.")
    if item.get("running"):
        raise ConflictError(f"{name} is running. Close it on the Frame first.")
    if kind == "android_lepton":
        raise ConflictError("It's installed inside a shared Lepton environment, not as files of its own. "
                            "Uninstall it from Android on the Frame.")
    if kind == 'devkit' or launcher.get('method') == 'devkit':
        raise ConflictError("Steam's Devkit tool can change other games. Only Remove reference is available here.")

    own = None
    if launcher.get("method") == "steam_shortcut":
        own = next((sc for sc in frame.active if sc["appid"] == launcher.get("appid")), None)
        if not own or own.get('devkit_gameid'):
            raise ConflictError("Can't verify this Steam shortcut. Check it on the Frame.")
        if item.get('shortcut_identity') != frame_existing._shortcut_identity(own):
            raise ConflictError('The Steam shortcut changed. Remove the reference and import again.')
    if own and not frame.steam_ready:
        raise ConflictError("Start Steam on the Frame and sign in first, so its Steam shortcut can go too.")
    if own and not any(row.get('appid') == own['appid'] and row.get('name') == own['name']
                       for row in frame.probe['cef']['shortcuts']):
        raise ConflictError("Can't verify this Steam shortcut. Check it on the Frame.")
    if any(not own or program != frame.exe(own) for program in frame.probe['opaque_launchers']):
        raise ConflictError("Can't check all launcher scripts. Check them on the Frame first.")

    found = {'files': [], 'data': [], 'flatpak': None, 'shortcut': own}

    if own and _opens_something_else(own, frame.check(own), flatpak_id=item.get("flatpak_id")):
        program = item.get("flatpak_id") or posixpath.basename(frame.exe(own))
        raise ConflictError(f"Its Steam shortcut opens something through {program}, "
                            "so deleting that program would remove more than this app.")

    if kind == "flatpak":
        app = item.get("flatpak_id")
        if [row.get('installation') for row in frame.rows('flatpaks') if row.get('id') == app] != ['user']:
            raise ConflictError("It's a system app, which Frame Control doesn't delete.")
        for sc in frame.shortcuts:
            if sc is not own and (app in sc['exe'] or app in sc['launch_options']
                                  or app in _split(sc['exe']) + _split(sc['launch_options'])):
                raise ConflictError(f"{sc['name']} in Steam also uses this app, so Frame Control won't delete it.")
        for entry in frame.rows('desktop_dependencies'):
            if app in entry['exec']:
                raise ConflictError(f"{entry['name']} also uses this app. Remove that desktop entry first.")
        if app in frame.probe['indirect_flatpaks']:
            raise ConflictError('Another launcher also uses this app. Check its shortcuts and scripts first.')
        path = f"{frame.home}/.var/app/{app}"
        frame.refuse_if_shared(path, own)
        found.update(flatpak=app, data=[path])
        return found

    instance = None
    if kind == "android_unlinked":
        folder = next((u for u in frame.rows("unmanaged_android") if u.get("folder") == item.get("android_folder")), None)
        if not folder or folder.get("is_symlink"):
            raise ConflictError(f"Frame Control can't confirm {name} on this Frame.")
        if (folder.get('apk_count') != 1 or not item.get('package') or folder.get('has_invalid_meta')
                or (folder.get('apk') or {}).get('package') != item['package']):
            raise ConflictError("Can't verify the imported Android package. Check its APK on the Frame.")
        frame.refuse_if_shared(folder["path"], None)
        found["files"] = [{"path": folder["path"], "type": "dir"}]
        instance = folder.get('verified_instance')
    elif kind == "native_desktop":
        entry = next((d for d in frame.rows("desktop_entries") if d.get("file") == item.get("desktop_file")), None)
        if not entry or entry.get("is_symlink"):
            raise ConflictError(f"Frame Control can't confirm {name} on this Frame.")
        if not item.get('desktop_identity') or item['desktop_identity'] != entry.get('identity'):
            raise ConflictError('Cannot verify the original desktop launcher. Remove the reference and import again.')
        words = _split(entry.get("exec") or "")
        if words[:1] != [entry.get("exec_token")] or _names_something(
                [w for w in words[1:] if w not in ('%U', '%u', '%F', '%f')]):
            raise ConflictError("Its desktop entry opens something through another program, "
                                "so deleting that program would remove more than this app.")
        check = {'token': entry['exec_token'], 'resolved': entry['resolved_exe']}
        desktop_path = f"{frame.home}/.local/share/applications/{entry['file']}"
        frame.refuse_if_shared(desktop_path, None, entry['file'])
        found["files"] = [_program_target(frame, check, desktop=entry), {"path": desktop_path, "type": "file"}]
    elif own:
        found["files"] = [_program_target(frame, frame.check(own), own)]
        hint = frame.check(own).get('script_hint') or {}
        if kind == 'android_shortcut' and (not item.get('package') or hint.get('apk_count') != 1
                                           or (hint.get('apk') or {}).get('package') != item['package']):
            raise ConflictError("Can't verify the imported Android package. Check its APK on the Frame.")
        instance = hint.get('verified_instance')
    else:
        raise ConflictError(f"Frame Control can't confirm which files belong to {name}.")
    if instance or kind in ('android_unlinked', 'android_shortcut'):
        found['files'][0]['package'] = item.get('package')
        if not frame.probe.get('containers_checked'):
            raise ConflictError("Can't check running Android apps. Check Lepton on the Frame first.")
        running = frame.probe['running_containers']
        instances = {str(instance), item.get('compat_id')}
        active = {container.removeprefix('lepton-steamlaunch-') for container in running
                  if container.startswith('lepton-steamlaunch-')}
        if active and not instance:
            raise ConflictError("Can't verify which Lepton instance is running. Close Android apps first.")
        if instances & active:
            raise ConflictError(f'{name} is running. Close it on the Frame first.')
    found["data"] = _data_paths(frame, own, instance, found['files'][0]['path'], item)
    return found


# ---- On the Frame -----------------------------------------------------------

REMOTE = r'''
import fcntl, stat

ANDROID_DATA = ('internal/data', 'data', 'var/lib/waydroid/data', 'android/data')
ANDROID_PACKAGE_DIRS = {base + suffix for base in ANDROID_DATA for suffix in ('/app', '/data')}
PROFILE_SCAN_LIMIT = 50000
PROC = '/proc'


def mounts():
    def decode(field):
        return re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), field)

    entries = []
    with open("/proc/self/mountinfo", encoding='utf-8', errors='surrogateescape') as table:
        for line in table:
            fields = line.split(' ')
            entries.append((fields[2], decode(fields[3]), decode(fields[4])))
    if not any(point == '/' for _, _, point in entries):
        raise OSError('Cannot check mounts')
    backing = max((entry for entry in entries if _path_within(HOME, entry[2])), key=lambda entry: len(entry[2]))
    device, root, point = backing
    home_root = os.path.normpath(os.path.join(root, os.path.relpath(HOME, point)))
    paths = {dest for _, _, dest in entries if dest.startswith(HOME + '/')}
    for entry in entries:
        source_device, source, dest = entry
        if source_device != device or entry == backing:
            continue
        if _path_within(source, home_root):
            paths.add(os.path.normpath(os.path.join(HOME, os.path.relpath(source, home_root))))
        elif _path_within(home_root, source) and not _path_within(HOME, dest):
            paths.add(HOME)
    return paths


def identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def profile_dependencies(paths, mounted):
    """Check every deletion target against bounded, possibly relocated profile trees."""
    if not paths:
        return set()
    shared = set()
    pending = []
    visited = set()
    remaining = PROFILE_SCAN_LIMIT
    try:
        selected = set(JOB['profile_roots'])
        for root in selected | {COMPATDATA, os.path.join(STEAM, 'steamapps/shadercache'), os.path.join(HOME, '.var/app')}:
            if root in selected:
                shared.update(target for target in paths if _path_within(target, root))
            try:
                os.lstat(root)
            except FileNotFoundError:
                continue
            if os.path.realpath(root) != root:
                raise OSError('linked profile root')
            pending.append(root)
        while pending:
            folder = pending.pop()
            if folder in visited:
                continue
            visited.add(folder)
            if not _path_within(folder, HOME) or any(_path_within(folder, point) for point in mounted):
                raise OSError('external profile')
            with os.scandir(folder) as entries:
                for entry in entries:
                    remaining -= 1
                    if remaining < 0:
                        raise OSError('cannot verify every profile')
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_symlink():
                        for dest in _path_dependencies(entry.path):
                            for target in paths:
                                if not _path_within(entry.path, target) and _path_within(dest, target):
                                    shared.add(target)
                        if entry.is_dir():
                            pending.append(os.path.realpath(entry.path, strict=True))
    except (OSError, ValueError):
        shared.update(paths)
    return shared


def look(want, mounted, manifest, *, data=False):
    path = want['path']
    try:
        root = os.lstat(path)
    except FileNotFoundError:
        return None
    out = dict(path=path, type=want['type'], program=want.get('program'), package=want.get('package'),
               size=0, count=0, names=[])
    right_type = stat.S_ISDIR(root.st_mode) if want['type'] == 'dir' else stat.S_ISREG(root.st_mode)
    if not right_type or not path.startswith(HOME + '/') or os.path.realpath(path) != path:
        return dict(out, problem='it is a link or not the expected type')
    if any(point == path or point.startswith(path + '/') or path.startswith(point + '/') for point in mounted):
        return dict(out, problem='a mounted folder or drive is involved')
    if not os.access(os.path.dirname(path), os.W_OK | os.X_OK):
        return dict(out, problem="Frame Control isn't allowed to change it")

    prefix = data and os.path.dirname(path) == COMPATDATA

    def visit(current, info):
        if len(manifest) >= PROFILE_SCAN_LIMIT or current.count('/') - path.count('/') > 128:
            raise OSError('too many files or subfolders to check safely')
        if info.st_dev != root.st_dev:
            raise OSError('another drive is connected inside it')
        relative = os.path.relpath(current, path)
        if prefix:
            linked = stat.S_ISLNK(info.st_mode) and any(_path_within(base, relative) for base in ANDROID_DATA)
            if linked or relative.lower().endswith('.apk') or relative in ANDROID_PACKAGE_DIRS:
                raise OSError('cannot verify exclusive ownership of Android data')
        if not data and current != path and current != out['program']:
            name = os.path.basename(current).lower()
            if stat.S_ISREG(info.st_mode) and not name.endswith('.apk'):
                if info.st_mode & 0o111:
                    raise OSError('it may contain another app')
                descriptor = os.open(current, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if os.read(descriptor, 4).startswith((b'PK\x03\x04', b'#!', b'\x7fELF', b'MZ')):
                        raise OSError('it may contain another app')
                finally:
                    os.close(descriptor)
            if (name.endswith(('.appimage', '.desktop', '.flatpak', '.flatpakref', '.exe', '.app', '.appdir'))
                    or name in ('apprun', 'meta.json', '__main__.py', '__main__.pyc')
                    or ('/' in relative and name in ('launch.sh', 'run-lepton.sh', 'package.json', 'index.js', 'index.node'))):
                raise OSError('it may contain another app')
            if name.endswith('.apk') and ('/' in relative or not out['package']
                                         or (_apk_meta(current) or {}).get('package') != out['package']):
                raise OSError('it may contain another app')
        manifest[relative] = identity(info)
        if stat.S_ISDIR(info.st_mode):
            if not os.access(current, os.R_OK | os.W_OK | os.X_OK):
                raise OSError("Frame Control isn't allowed to change everything in it")
            names = sorted(os.listdir(current))
            if current == path:
                out['names'] = names
            for name in names:
                child = os.path.join(current, name)
                visit(child, os.lstat(child))
        else:
            out['size'] += info.st_size
            out['count'] += 1

    try:
        visit(path, root)
        if out['package'] and sum(name.lower().endswith('.apk') for name in manifest) != 1:
            raise OSError('cannot verify the imported Android package')
        if prefix:
            android = bool(JOB['files'] and JOB['files'][0].get('package'))
            lepton = any(base in manifest and stat.S_ISDIR(manifest[base][2]) for base in ANDROID_DATA)
            proton = 'pfx' in manifest and stat.S_ISDIR(manifest['pfx'][2])
            matches = lepton and 'pfx' not in manifest if android else proton and not lepton
            if not matches:
                raise OSError('cannot verify this save folder belongs to the app')
    except OSError as exc:
        return dict(out, problem=str(exc))
    out['inventory'] = hashlib.sha256(json.dumps(manifest).encode()).hexdigest()
    return out


def relative_script(executable, argv):
    """A process can change directory after opening a script, so its current cwd can't prove an alias safe."""
    program = os.path.basename(executable)
    if not re.fullmatch(r'python[.0-9]*|perl|ruby|node|(?:ba|da|a|k|z)?sh', program):
        return False
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg == '--':
            index += 1
            break
        if not arg.startswith('-') or arg == '-':
            break
        if program.startswith('python'):
            if arg in ('-c', '-m'):
                return False
            if arg in ('-X', '-W', '--check-hash-based-pycs'):
                index += 1
        elif arg == ('-c' if program.endswith('sh') else '-e'):
            return False
        index += 1
    return index < len(argv) and argv[index] not in ('', '-') and not os.path.isabs(argv[index])


def users(paths):
    if not paths:
        return None
    home = os.fsencode(HOME + '/')
    programs = {os.path.basename(item.get('program') or item['path']) for item in JOB['files']}
    for pid in filter(str.isdigit, os.listdir(PROC)):
        if int(pid) == os.getpid():
            continue
        base = os.path.join(PROC, pid)
        try:
            with open(base + '/status', 'rb') as status:
                fields = dict(line.split(b':', 1) for line in status if b':' in line)
            if str(os.getuid()).encode() not in fields[b'Uid'].split() or fields[b'State'].strip().startswith(b'Z'):
                continue
            executable = os.readlink(base + '/exe')
            cwd = os.readlink(base + '/cwd')
            used = [executable, cwd]
            for fd in os.listdir(base + '/fd'):
                try:
                    used.append(os.readlink(base + '/fd/' + fd))
                except FileNotFoundError:
                    continue
            with open(base + '/cmdline', 'rb') as cmd:
                args = cmd.read(65537)
                if len(args) > 65536:
                    raise OSError('incomplete program arguments')
                argv = os.fsdecode(args).split('\0')
                if any(not os.path.isabs(arg) and os.path.basename(arg) in programs for arg in argv):
                    return 'a running program'
                used.extend(argv)
                if relative_script(executable, argv):
                    return 'a running program'
                for index, arg in enumerate(argv):
                    if os.path.isabs(arg):
                        used.extend(_path_dependencies(arg))
                    elif index and arg and not arg.startswith('-') and argv[index - 1] not in ('-c', '-e', '-m'):
                        operand = os.path.join(cwd, arg)
                        if os.path.lexists(operand) or '/' in arg:
                            used.extend(_path_dependencies(operand))
            with open(base + '/maps', 'rb') as mappings:
                for line in mappings:
                    if home in line:
                        used.append(os.fsdecode(line[line.index(b'/'):-1]).replace(r'\012', '\n'))
        except (FileNotFoundError, ProcessLookupError):
            if not os.path.exists(base):
                continue
            raise
        if any(value == path or value.startswith(path + '/') for value in used for path in paths):
            return (_read_text(base + '/comm') or 'a program').strip()
    return None


def remove(path, manifest):
    """Unlink only inspected entries, relative to their verified, open parent directories."""
    def unlink(parent, name, relative):
        expected = manifest[relative]
        if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected:
            raise OSError('Files changed during removal')
        if not stat.S_ISDIR(expected[2]):
            os.unlink(name, dir_fd=parent)
            return
        folder = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            if identity(os.fstat(folder)) != expected:
                raise OSError('Folder changed during removal')
            children = sorted(os.listdir(folder))
            for child in children:
                key = child if relative == '.' else os.path.join(relative, child)
                if key not in manifest:
                    raise OSError('New files appeared during removal')
                unlink(folder, child, key)
            if identity(os.stat(name, dir_fd=parent, follow_symlinks=False))[:2] != expected[:2]:
                raise OSError('Folder moved during removal')
            os.rmdir(name, dir_fd=parent)
        finally:
            os.close(folder)

    parent = os.open(os.path.dirname(path), os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        unlink(parent, os.path.basename(path), '.')
    finally:
        os.close(parent)


def execute():
    if _headset_id() != JOB['headset_id']:
        return {'error': 'Another Frame is connected now.'}
    artwork = os.path.join(HOME, '.local/share/frame-control/imported-artwork', JOB['id'])
    try:
        os.lstat(artwork)
    except FileNotFoundError:
        pass
    else:
        return {'error': 'Reset custom artwork for this app first so Steam keeps your changes.'}
    targets = JOB['files'] + JOB['data']
    if JOB['delete']:
        inventory = collect_inventory()
        if inventory['inventory_token'] != JOB['inventory_token']:
            return {'error': 'Apps or shortcuts on the Frame have changed.'}
    mounted = mounts()
    manifests = [{} for target in targets]
    count = len(JOB['files'])
    seen = [look(target, mounted, manifest, data=index >= count)
            for index, (target, manifest) in enumerate(zip(targets, manifests))]
    shared = profile_dependencies([item['path'] for item in seen if item and not item.get('problem')], mounted)
    for item in seen:
        if item and item['path'] in shared:
            item['problem'] = 'another app profile may use these files'
    app = JOB['flatpak']
    if JOB['delete']:
        if any(not now or now.get('problem') or now['inventory'] != want['inventory']
               for now, want in zip(seen, targets)):
            return {'error': 'The files on the Frame have changed.'}
    try:
        in_use = users([item['path'] for item in seen if item and not item.get('problem')])
    except (OSError, ValueError, KeyError):
        return {'error': "Can't check all running programs. Close them on the Frame or use Remove reference."}
    if app:
        active = subprocess.check_output(['flatpak', 'ps', '--columns=application'], text=True, timeout=10)
        if app in active.split():
            in_use = app
    if not JOB['delete']:
        return {'files': seen[:count], 'data': [item for item in seen[count:] if item], 'in_use': in_use}
    if in_use:
        return {'error': 'The app was started again.'}
    if mounted != mounts() or _headset_id() != JOB['headset_id']:
        return {'error': 'The Frame or its mounts have changed.'}
    if app:
        result = subprocess.run(['flatpak', 'uninstall', '--user', '-y', '--noninteractive', '--', app],
                                capture_output=True, timeout=300)
        if result.returncode:
            return {'failed': [{'path': app, 'data': False, 'error': 'Check Flatpak on the Frame.'}]}
    for index, (item, manifest) in enumerate(zip(seen, manifests)):
        try:
            if app:
                expected = [row for row in inventory['flatpaks'] if row['id'] != app]
                if dict(collect_inventory(), inventory_token=None) != dict(inventory, inventory_token=None, flatpaks=expected):
                    raise OSError('Apps or shortcuts on the Frame have changed.')
            if index or app:
                if profile_dependencies([item['path']], mounted):
                    raise OSError('another app profile may use these files')
                if users([item['path']]):
                    raise OSError('in use on the Frame')
            if mounted != mounts():
                raise OSError('Mounts changed during removal')
            remove(item['path'], manifest)
        except (OSError, ValueError, KeyError) as exc:
            return {'failed': [{'path': item['path'], 'data': index >= count, 'error': str(exc)}]}
    return {'failed': []}


lock = os.open(HOME, os.O_RDONLY | os.O_DIRECTORY)
try:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print(json.dumps(execute()))
finally:
    os.close(lock)
'''


def _on_frame(item_id, headset_id, files, data, flatpak, profile_roots, inventory_token=None):
    job = dict(id=item_id, headset_id=headset_id, files=files, data=data, flatpak=flatpak,
               profile_roots=profile_roots, inventory_token=inventory_token, delete=inventory_token is not None)
    source = frame_existing._build_probe_script(run=False)
    script = f'{source}\nJOB = json.loads({json.dumps(job)!r})\n{REMOTE}'
    raw = frame_android.ssh('python3 -', input=script, timeout=900 if job['delete'] else 180)
    try:
        out = json.loads(raw.strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = None
    if not isinstance(out, dict):
        raise FrameError("The Frame gave no clear answer about the app's files. Check it on the Frame.")
    if out.get('error'):
        raise ConflictError(f"{out['error']} No files were deleted. Look at it again before deleting.")
    if job['delete'] and not isinstance(out.get('failed'), list):
        raise FrameError('No deletion result received.')
    return out


# ---- Preview and delete -----------------------------------------------------

def _plan(item_id, device_id, import_ref):
    if not isinstance(item_id, str) or not frame_existing.IMPORT_ID_RE.fullmatch(item_id):
        raise FrameError("Invalid imported app ID.")
    probe = frame_existing.probe_frame()
    headset_id = frame_existing._valid_headset_id(probe.get("headset_id"))
    saved = frame_existing.saved_items_for(headset_id=headset_id, device_id=device_id)
    item = next((i for i in frame_existing.reconcile_items(saved, probe) if i["id"] == item_id), None)
    if not item:
        raise NotFoundError("That imported app is not registered for this Frame.")
    frame_existing._check_import_ref(item, import_ref)
    if import_ref == 'legacy':
        raise ConflictError('Cannot verify this older import. Remove the reference and import again.')
    if not headset_id:
        raise ConflictError("Frame Control can't tell which Frame this is, so it won't delete anything.")
    frame = _Frame(probe)
    found = _find(item, frame)
    seen = _on_frame(item_id, headset_id, found["files"], [{"path": p, "type": "dir"} for p in found["data"]],
                     flatpak=found["flatpak"], profile_roots=probe['profile_roots'])
    if seen["in_use"]:
        raise ConflictError(f"{item['name']} is in use on the Frame ({seen['in_use']}). Close it first.")
    for want, now in zip(found["files"], seen["files"]):
        if not now:
            raise ConflictError(f"{frame.show(want['path'])} is no longer on the Frame.")
        if now.get("problem"):
            raise ConflictError(f"Frame Control won't delete {frame.show(want['path'])}: {now['problem']}.")
    found["files"] = seen["files"]
    found["data"] = [entry for entry in seen["data"] if not entry.get("problem")]
    current = frame_existing.saved_items_for(headset_id=headset_id, device_id=device_id)
    if not any(row['id'] == item_id and row['import_ref'] == import_ref for row in current):
        raise ConflictError('This imported app changed. Refresh the list and open its details again.')
    agreed = [headset_id, item_id, import_ref, probe['inventory_token'], found]
    found["token"] = hashlib.sha256(json.dumps(agreed, sort_keys=True).encode()).hexdigest()
    return item, frame, headset_id, found


def preview(item_id, device_id=None, *, import_ref):
    """What deleting this imported app would remove. Changes nothing."""
    try:
        item, frame, _, found = _plan(item_id, device_id, import_ref)
    except NotFoundError:
        raise
    except ConflictError as e:
        return {"id": item_id, "can_delete": False, "reason": str(e)}
    return {
        "id": item_id, "import_ref": import_ref, "name": item["name"], "can_delete": True, "token": found["token"],
        "files": [{"path": frame.show(f["path"]), "folder": f["type"] == "dir", "size": f["size"], "count": f["count"],
                   "names": f["names"][:MAX_NAMES], "more": max(0, len(f["names"]) - MAX_NAMES)}
                  for f in found["files"]],
        "flatpak": found["flatpak"],
        "shortcut": found["shortcut"]["name"] if found["shortcut"] else None,
        "data": [{"path": frame.show(d["path"]), "size": d["size"]} for d in found["data"]],
    }


def delete(item_id, token, delete_data=False, device_id=None, *, import_ref):
    """Delete an imported app that preview() described, and forget its reference."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise FrameError("Look at what will be deleted first.")
    if not frame_android._install_lock.acquire(blocking=False):  # an install may be writing to the same folders
        raise ConflictError("An install is running. Delete the app when it has finished.")
    try:
        item, frame, headset_id, found = _plan(item_id, device_id, import_ref)
        if found["token"] != token:
            raise ConflictError("The app changed on the Frame since you looked. Nothing was deleted. "
                                "Look at it again before deleting.")
        name, warnings = item["name"], []
        data = found["data"] if delete_data else []
        try:
            failed = _on_frame(item_id, headset_id, found['files'], data, found['flatpak'],
                               frame.probe['profile_roots'], frame.probe['inventory_token'])['failed']
        except ConflictError:
            raise
        except FrameError as exc:
            raise FrameError(f"Couldn't confirm deletion of {name}. Files may already be gone. "
                             "Refresh status and check the files and any Steam shortcut before trying again. "
                             "Use Remove reference only if the app is gone.") from exc
        if failed:
            failure = failed[0]
            where = f"{frame.show(failure['path'])}: {failure['error']}"
            raise FrameError(f"Could not delete all of {name}. Some files may be gone. Check {where}. "
                             "Refresh status and check any Steam shortcut before removing the reference.")
        if found['shortcut']:
            expected = dict(found['shortcut'], id=item_id, headset_id=headset_id)
            try:
                result = json.loads(frame_android.shortcut_tool('remove-imported', json.dumps(expected)))
            except (FrameError, OSError, ValueError):
                result = None
            if not isinstance(result, dict) or result.get('removed') is not True:
                raise FrameError(f"Deleted {name}'s files, but couldn't confirm Steam shortcut removal. "
                                 "Check the original Steam account and remove only the matching shortcut. "
                                 "Refresh status, then choose Remove reference.")
            warnings.extend(result.get('warnings') or [])
        try:
            frame_existing.forget(item_id, headset_id=headset_id, device_id=device_id, import_ref=import_ref)
        except (NotFoundError, ConflictError):
            pass
        except (OSError, FrameError) as exc:
            raise FrameError(f'Deleted {name}, but could not remove its reference. Refresh status and choose Remove reference.') from exc
    finally:
        frame_android._install_lock.release()
    message = f"Deleted {name} from the Frame."
    if found["data"] and not delete_data:
        message += " The listed external saves and app data are still there."
    return {"message": " ".join([message, *warnings]), "removed": item, "warnings": warnings}
