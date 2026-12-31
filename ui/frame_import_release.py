"""Update an imported native app in place from its publisher's install manifest.

The manifest is the one behind "Install with Frame Control" links (docs/web-install.md).
check() reads it and the installed version, and changes nothing. apply() takes the token
check() returned, downloads the file it named and replaces the app's folder on the Frame.
See docs/import-existing.md. Python stdlib only, 3.9 compatible.
"""
import json
import os
import posixpath
import re
import secrets
import shlex
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

import frame_android
import frame_existing as existing
import frame_host
import frame_titles
import frame_webinstall
from frame_existing import ConflictError, FrameError, NotFoundError

TMP_PREFIX = "frame-import-update-"  # then the server's PID, for server.sweep_tmp
PLAN_TTL = 600
MAX_PLANS = 8
CHANGED = "The app, its launcher or the headset changed. Refresh status and check again."
RELEASE_TAG = re.compile(r"/releases/download/([^/]+)/")
VERSION = re.compile(r"v?(\d{1,9})\.(\d{1,9})(?:\.(\d{1,9}))?(?:-([0-9A-Za-z.-]{1,64}))?(?:\+[0-9A-Za-z.-]{1,64})?", re.ASCII)

_plans = {}
_lock = threading.Lock()


def clear_plans():
    with _lock:
        _plans.clear()


def version_key(text):
    """Semantic version order, or None. 1.0.0 is newer than its betas, beta.10 than beta.9."""
    m = VERSION.fullmatch(text.strip()) if isinstance(text, str) else None
    if not m:
        return None
    pre = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in m[4].split(".")] if m[4] else []
    return int(m[1]), int(m[2]), int(m[3] or 0), not pre, pre


def manifest_url(link):
    """The manifest's https URL, from itself or from a frame-control://install?manifest= link."""
    link = link.strip() if isinstance(link, str) else ""
    try:
        u = urlsplit(link)
        if u.scheme.lower() == "frame-control":
            query = parse_qs(u.query)
            link = query["manifest"][0] if u.netloc == "install" and list(query) == ["manifest"] else ""
    except ValueError:
        link = ""
    if not link:
        raise FrameError("Paste the app's install link. It starts with frame-control://install?manifest= or https://")
    scheme, separator, rest = link.partition(":")
    return scheme.lower() + separator + rest


# Runs on the Frame. Paths come from the reconciled import, never from the manifest or the page.
_REMOTE = r'''
import ctypes, errno, fcntl, filecmp, stat, sys, tempfile, zipfile

HOME = os.path.realpath(os.path.expanduser("~"))
ROOT = os.path.join(HOME, root)
CHANGED = "The app or headset changed. Refresh status and check again."

def require(ok, message=CHANGED):
    if not ok:
        sys.exit(message)

AMBIGUOUS = "Can't identify another shortcut's program. Use the app's own installer."

def executable_path(token, start, search=None):
    path = os.path.expanduser(token)
    if "/" in path:
        return os.path.realpath(os.path.join(HOME, start, path))
    if not path:
        return ""
    # A ZIP could add a command earlier in the search order. Stop at the
    # first executable or the first candidate the update could change.
    directories = os.get_exec_path() if search is None else search.split(os.pathsep)
    for directory in directories:
        candidate = os.path.realpath(os.path.join(HOME, start, directory, path))
        if _path_within(candidate, ROOT) or (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
            return candidate
    return ""

def shortcut_executable(shortcut, *, selected=False):
    # Use discovery's literal-file and quoting rules. Only a path with an
    # explicit base can authorize replacing the selected app.
    start = os.path.expanduser(_normalize_shortcut_start_dir(shortcut.get("start_dir")))
    token = _parse_exec_token(shortcut.get("exe"), start)
    if selected:
        path = os.path.expanduser(token)
        require("/" in path and (os.path.isabs(path) or (os.path.isabs(start) and os.path.isdir(start))))
    return executable_path(token, start), start, token

SHELLS = {"sh", "bash", "dash", "ash", "ksh", "zsh"}

def launcher_kind(token, target):
    for program in (os.path.basename(token), os.path.basename(target)):
        if program == "env":
            return "env"
        if program in SHELLS:
            return "shell"
        if re.fullmatch(r"python[0-9.]*", program):
            return "python"
        if program in {"node", "ruby", "perl", "lua"}:
            return "script"
    return None

def literal(value):
    require(value and not any(c in value for c in "$*?[`"), AMBIGUOUS)
    return value

def env_program(args, start):
    search = None
    for word in args:
        if word in ("-i", "--ignore-environment"):
            search = os.defpath
        elif word.startswith("PATH="):
            search = word[5:]
        elif word == "--" or re.match(r"^[A-Za-z_]\w*=", word):
            continue
        else:
            require(not word.startswith("-"), AMBIGUOUS)
            if search and "/" not in word:
                literal(search)
            return word, executable_path(literal(word), start, search), search
    return "", "", search

def script_operand(kind, args):
    # Only skip options whose arity we know. In particular, a command
    # string (-c) is not a filename and must never be evaluated.
    for arg in args:
        if arg == "--":
            return next(args, "")
        if not arg.startswith("-") and not (kind == "shell" and arg.startswith("+")):
            return arg
        if kind == "shell":
            if arg in ("--noprofile", "--norc", "--posix") or re.fullmatch(r"[-+][aefhkmnptuvxBCEHPT]+", arg):
                continue
        if kind == "python":
            if re.fullmatch(r"-[bBdEhiIOPqRsSuvVx]+", arg):
                continue
            if arg in ("-W", "-X", "--check-hash-based-pycs"):
                require(next(args, None) is not None, AMBIGUOUS)
                continue
            if arg.startswith(("-W", "-X")):
                continue
        sys.exit(AMBIGUOUS)
    return None

def indirect_targets(shortcut, target, start, token):
    # Never interpret command strings or treat arguments to a script as files.
    kind = launcher_kind(token, target)
    if not kind:
        return
    raw = shortcut.get("exe") or ""
    options = shortcut.get("launch_options") or ""
    try:
        args = shlex.split(options)
        if _normalize_shortcut_exe(raw) != token:
            words = shlex.split(raw)
            args = words[words.index(token) + 1:] + args
    except ValueError:
        sys.exit(AMBIGUOUS)
    args = iter(args)
    search = None
    if kind == "env":
        command, wrapped, search = env_program(args, start)
        yield wrapped
        kind = launcher_kind(command, wrapped)
        require(kind != "env", AMBIGUOUS)
    if not kind:
        return
    operand = script_operand(kind, args)
    if operand is None:
        return
    script = os.path.realpath(os.path.join(HOME, start, os.path.expanduser(literal(operand))))
    yield script
    # Bash tries a bare script in its working directory first, even if it
    # isn't executable. Only then can PATH supply it. Steam's inherited
    # search path need not be the same as the remote probe's.
    if kind == "shell" and "/" not in operand and not os.path.isfile(script):
        require(search is not None, AMBIGUOUS)
        yield executable_path(operand, start, literal(search) if search else search)

def check_folder_ownership(rows, cef, launcher):
    # VERSION and the backup belong to the whole folder. Include shortcuts
    # that weren't imported and those Steam hasn't flushed to disk yet.
    for shortcuts in [*rows.values(), cef.get("shortcuts", [])]:
        for shortcut in shortcuts:
            target, start, token = shortcut_executable(shortcut)
            require(token, AMBIGUOUS)
            for path in (target, *indirect_targets(shortcut, target, start, token)):
                require(path == launcher or not _path_within(path, ROOT),
                        "Another Steam shortcut uses this app's folder. Use the app's own installer.")

def check_shortcut():
    cef = _cef_probe()
    accounts, rows, errors = _read_vdf_accounts(strict=True)
    active = cef.get("active_account") or (accounts[0] if len(accounts) == 1 else None)
    require(active == account and account not in errors, "Steam account changed. Check again.")
    require(not errors and isinstance(cef.get("shortcuts"), list) and not cef.get("shortcuts_incomplete"),
            "Couldn't check the other Steam shortcuts. Check again.")
    require(appid not in cef.get("running_appids", []), "The app is running. Close it, then check again.")
    launcher = os.path.join(ROOT, exe)
    fields = []
    for shortcuts, required in ((rows.get(account, []), True), (cef.get("shortcuts", []), False)):
        matches = [s for s in shortcuts if s.get("appid") == appid]
        if not matches and not required:
            continue
        require(len(matches) == 1)
        target, _, _ = shortcut_executable(matches[0], selected=True)
        require(target == launcher)
        fields.append([matches[0].get(k) for k in ("exe", "start_dir", "launch_options", "devkit_gameid")])
    check_folder_ownership(rows, cef, launcher)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()

def check_app():
    with open("/etc/machine-id") as f:
        mid = f.read().strip()
    require(hashlib.sha256(("frame-control-headset:" + mid).encode()).hexdigest()[:16] == headset)
    require(os.path.realpath(ROOT) == ROOT and os.path.isdir(ROOT) and not os.path.ismount(ROOT))
    st = os.lstat(ROOT)
    require(st.st_uid == os.getuid())
    launcher = os.path.join(ROOT, exe)
    require(os.path.isfile(launcher) and not os.path.islink(launcher))
    version = read_version(ROOT)
    if version is None:
        # A path like moon/run.sh may include a ZIP wrapper. Without a
        # marker or a confirmed wrapper we can't safely choose its parent.
        require(wrapper or "/" not in exe, "Can't identify the app's folder. Use the app's own installer.")
        # A short manifest path can otherwise turn Moon/bin into the app
        # and hide Moon/VERSION from the downgrade check.
        parent = os.path.dirname(ROOT)
        while parent.startswith(HOME + "/"):
            require(not os.path.lexists(os.path.join(parent, "VERSION")),
                    "The app's version is in a different folder. Use the app's own installer.")
            parent = os.path.dirname(parent)
    return dict(version=version, launcher=digest(launcher), shortcut=check_shortcut(), install=identity(ROOT))

def has_open_app_file(pid, args):
    # A script may have changed cwd after the interpreter opened it.
    # A writable handle would follow the old install into the backup.
    proc = "/proc/" + pid
    try:
        fds = os.listdir(proc + "/fd")
    except OSError:
        return False  # inaccessible process or one that has already exited
    for fd in fds:
        handle = proc + "/fd/" + fd
        try:
            path = os.readlink(handle)
        except OSError:
            continue
        if path != ROOT and not path.startswith(ROOT + "/"):
            continue
        name = os.fsencode(os.path.basename(path))
        if any(os.path.basename(arg) == name for arg in args):
            return True
        try:
            # Even a read-only directory handle can open a save for writing
            # relative to the old install after the process changes cwd.
            if stat.S_ISDIR(os.stat(handle).st_mode):
                return True
            with open(proc + "/fdinfo/" + fd) as info:
                flags = next(line for line in info if line.startswith("flags:"))
            if int(flags.split()[1], 8) & os.O_ACCMODE:
                return True
        except (OSError, StopIteration, ValueError, IndexError):
            return True  # known app file, can't establish that it's read-only
    return False

def is_running():
    prefix = os.fsencode(ROOT + "/")
    for pid in filter(str.isdigit, os.listdir("/proc")):
        for name in ("exe", "cwd"):
            try:
                path = os.readlink("/proc/%s/%s" % (pid, name))
            except OSError:
                continue
            if (path + "/").startswith(ROOT + "/"):
                return True
        args = []
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                args = f.read(65536).split(b"\0")
            cwd = os.readlink("/proc/%s/cwd" % pid)
            if any(os.path.realpath(os.path.join(cwd, os.fsdecode(arg))).startswith(ROOT + "/")
                   for arg in args if arg):
                return True
        except OSError:
            pass
        if has_open_app_file(pid, args):
            return True
        # A shared writable mapping can still change a save after close(fd).
        try:
            with open("/proc/%s/maps" % pid, "rb") as maps:
                for line in maps:
                    if prefix not in line:
                        continue
                    fields = line.split(None, 5)  # keep spaces in the mapped file's path
                    if (len(fields) == 6 and fields[5].startswith(prefix)
                            and b"w" in fields[1] and fields[1].endswith(b"s")):
                        return True
        except OSError:
            continue  # process exited or its mappings aren't visible
    return False

def read_version(folder):
    # A marker below the proposed root means we'd be replacing a container
    # of apps. Check both the live and the unpacked launcher path.
    inner = os.path.dirname(exe)
    while inner:
        require(not os.path.lexists(os.path.join(folder, inner, "VERSION")),
                "The app's version is in a different folder. Use the app's own installer.")
        inner = os.path.dirname(inner)
    path = os.path.join(folder, "VERSION")
    message = "Can't read the app's VERSION file. Use the app's own installer."
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(st.st_mode) and st.st_size <= 200, message)
    try:
        with open(path, encoding="utf-8-sig") as f:
            version = f.read(201).strip()
    except (OSError, ValueError):
        sys.exit(message)
    require(re.fullmatch(version_pattern, version, re.ASCII), message)
    return version

def installed_files(folder_root, links=None):
    """Everything in the folder, by relative path: enough to notice a change."""
    found, device = {}, os.lstat(folder_root).st_dev
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(folder_root, onerror=fail):
        for name in dirs + files:
            path = os.path.join(folder, name)
            st = os.lstat(path)
            require(st.st_dev == device, "Another drive is connected inside the app's folder. Use the app's own installer.")
            relative = os.path.relpath(path, folder_root)
            found[relative] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)
            if links is not None and not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1:
                require(stat.S_ISREG(st.st_mode), "This app has a hard-linked special file. Use its own installer.")
                links.setdefault((st.st_ino, st.st_nlink), []).append(relative)
    return found

def linked_copies(links, entries, folders):
    """Each alias must link to a staged copy, never to the live install or backup."""
    aliases = {}
    for (_, count), names in links.items():
        require(len(names) == count and not any(p in entries or p in folders for p in names),
                "This update could break a hard link to a shared file. Use the app's own installer.")
        # The inventory and copy pass visit paths in the same order.
        for name in names[1:]:
            aliases[name] = names[0]
    return aliases

def package(z):
    """Files and required directories relative to the confirmed app folder."""
    entries, folders, total = {}, set(), 0
    infos = z.infolist()
    require(len(infos) <= max_entries, "The download has too many files.")
    for info in infos:
        name, kind = info.filename, stat.S_IFMT(info.external_attr >> 16)
        path = posixpath.normpath(name)
        require(not name.startswith("/") and "\\" not in name and path.split("/")[0] != ".."
                and kind in (0, stat.S_IFREG, stat.S_IFDIR), "The download has a link or an unsafe path in it.")
        if path == ".":
            continue
        if info.is_dir() or kind == stat.S_IFDIR:
            require(not info.file_size, "The download has a folder with file contents.")
            folders.add(path)
            continue
        require(path not in entries, "The download has the same file twice.")
        entries[path] = info
        total += info.file_size
    require(total <= max_unpacked, "The download is too large when unpacked.")
    tops = {p.split("/")[0] for p in entries.keys() | folders}
    layout = "The download is laid out differently from the installed app. Use the app's own installer."
    if wrapper or exe not in entries:
        require(len(tops) == 1 and all("/" in p for p in entries), layout)
        top = next(iter(tops))
        require(top == wrapper if wrapper else top.casefold() == os.path.basename(ROOT).casefold(), layout)
        entries = {p.split("/", 1)[1]: i for p, i in entries.items()}
        folders = {p.split("/", 1)[1] for p in folders if p != top}
    # Include parents of explicit empty directories as well as file parents.
    for path in entries.keys() | folders:
        parent = posixpath.dirname(path)
        while parent and parent not in folders:
            folders.add(parent)
            parent = posixpath.dirname(parent)
    require(folders.isdisjoint(entries), "The download has a file and a folder with the same name.")
    require(exe in entries, layout)
    return entries, folders, total

def unpack(z, entries, folders, dest, before):
    for folder in sorted(folders):
        os.mkdir(os.path.join(dest, folder), 0o700)
    for path, info in entries.items():
        target = os.path.join(dest, path)
        with z.open(info) as src, open(target, "xb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        # DOS ZIPs can store Windows' default 0666 in the Unix mode field.
        # Start private and infer owner execute only for the launcher and programs.
        dos = info.create_system == 0
        execute_bits = stat.S_IXUSR if dos else 0o111
        unix_mode = 0o600 if dos else info.external_attr >> 16
        mode = unix_mode & 0o777
        # ZIP writers without Unix permissions often store just 0600.
        # Explicit helper modes take precedence over the previous install.
        if path != exe and unix_mode in (0, 0o600):
            if path in before and stat.S_ISREG(before[path][0]):
                mode |= before[path][0] & execute_bits
            if not (mode & stat.S_IXUSR):
                # A helper previously run through a shell may now be executed directly.
                with open(target, "rb") as f:
                    if f.read(4).startswith((b"#!", b"\x7fELF")):
                        mode |= stat.S_IXUSR
        mode = (mode or 0o644) | 0o600
        if path == exe:
            mode |= execute_bits
        os.chmod(target, mode)

def keep_added(entries, folders, before, aliases, dest):
    """Copy what the new version doesn't have, so saves or settings in the folder aren't lost."""
    for path, (mode, *_rest) in before.items():
        if path in entries or path in folders:
            require(stat.S_ISDIR(mode) if path in folders else stat.S_ISREG(mode),
                    "A file conflicts with a folder or link in this app. Use the app's own installer.")
            continue
        source, target = os.path.join(ROOT, path), os.path.join(dest, path)
        if stat.S_ISDIR(mode):
            os.makedirs(target, exist_ok=True)
        elif stat.S_ISLNK(mode) or stat.S_ISREG(mode):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if path in aliases:
                try:
                    os.link(os.path.join(dest, aliases[path]), target, follow_symlinks=False)
                except OSError:
                    sys.exit("Couldn't preserve a hard link in the app folder. Use the app's own installer.")
            else:
                shutil.copy2(source, target, follow_symlinks=False)
        else:
            sys.exit("The app folder contains a special file that can't be copied. Use the app's own installer.")
    # os.walk inventories parents first. Finish copying before restoring
    # restrictive directory modes, from the deepest directories up.
    for path, (mode, *_rest) in reversed(before.items()):
        if stat.S_ISDIR(mode):
            os.chmod(os.path.join(dest, path), stat.S_IMODE(mode))

def rename(a, b, flags):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), flags):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))

def exchange(a, b):
    rename(a, b, 2)  # RENAME_EXCHANGE

BACKUP = ROOT + backup_suffix
PARENT, NAME = os.path.split(ROOT)
PREFIX = "." + NAME + ".frame-update-"
MARKER = "user.frame-control.previous"
COLLISION = "The backup folder is unrecognized or changed. Move it aside and check again."

def identity(path, files=None):
    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    require(stat.S_ISDIR(st.st_mode) and not os.path.ismount(path), COLLISION)
    inventory = installed_files(path) if files is None else files
    return [st.st_dev, st.st_ino, stat.S_IMODE(st.st_mode),
            hashlib.sha256(repr(sorted(inventory.items())).encode()).hexdigest()]

leftovers = []

def remove_directory(name, device, inode, parent=None):
    """Only adjust disposable directories. Never chmod files or follow symlinks."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino, st.st_uid) != (device, inode, os.getuid()):
            raise OSError("Unexpected directory")
        if st.st_mode & 0o700 != 0o700:
            os.fchmod(fd, 0o700)
        for child in os.listdir(fd):
            entry = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode):
                remove_directory(child, device, entry.st_ino, fd)
            else:
                os.unlink(child, dir_fd=fd)
        if not os.path.samestat(st, os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise OSError("Directory changed during cleanup")
        os.rmdir(name, dir_fd=parent)
    finally:
        os.close(fd)

def discard(path, expected, *, backup=False):
    try:
        if backup:
            require(identity(path) == expected, COLLISION)
        remove_directory(path, expected[0], expected[1])
    except (OSError, RuntimeError, SystemExit):
        leftovers.append("~/" + os.path.relpath(path, HOME))

def cleanup_notice():
    return "".join(" Couldn't remove the leftover folder " + path + "." for path in leftovers)

def publish_backup(path, previous, replace):
    require(identity(path) == previous and identity(BACKUP) == replace, COLLISION)
    if replace is None:
        rename(path, BACKUP, 1)  # RENAME_NOREPLACE
    else:
        exchange(path, BACKUP)
        # Only delete the unchanged backup we just moved out of the way.
        discard(path, replace, backup=True)

def backup_record():
    # The marker travels with the new install at the instant of exchange.
    # Never infer ownership from a staging prefix or a backup's name.
    try:
        record = json.loads(os.getxattr(ROOT, MARKER))
    except OSError as e:
        if e.errno != errno.ENODATA:
            raise
        return None, None
    except ValueError:
        sys.exit(COLLISION)
    require(isinstance(record, dict) and record.get("previous"), COLLISION)
    name = record.get("stage")
    require(isinstance(name, str) and name.startswith(PREFIX) and "/" not in name, COLLISION)
    return record, os.path.join(PARENT, name)

def recover():
    record, pending = backup_record()
    current = identity(BACKUP)
    if not record:
        require(current is None, COLLISION)
        return None
    previous = record["previous"]
    if current == previous:
        return current
    if not os.path.lexists(pending) and current is None:
        return None  # the user moved the completed backup away
    require(current is None or current == record.get("replace"), COLLISION)
    publish_backup(pending, previous, current)
    return previous

def check_version(staged, before):
    version = read_version(staged)
    if version is None:
        require("VERSION" not in before, "The download has no VERSION file. Use the app's own installer.")
        return
    if offered:
        match = re.fullmatch(version_pattern, version, re.ASCII)
        require(match and [int(match[1]), int(match[2]), int(match[3] or 0), match[4]] == offered,
                "The download's version doesn't match the publisher's offer. Check again.")

def update():
    archive_path = os.path.join(HOME, archive)
    staging_id = None
    lock = os.open(PARENT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(check_app() == stamp)
        require(not is_running(), "The app is running. Close it, then check again.")
        replace = recover()
        require(digest(archive_path) == sha256, "The download was damaged on the way to the headset. Try again.")
        with zipfile.ZipFile(archive_path) as z:
            entries, folders, size = package(z)
            now, new = set(os.listdir(ROOT)), {p.split("/")[0] for p in entries.keys() | folders}
            require(len(now - new) <= len(now & new),
                    "The app's folder holds other files too. Use the app's own installer.")
            links = {}
            before = installed_files(ROOT, links)
            aliases = linked_copies(links, entries, folders)
            size += sum(s for p, (m, s, *_r) in before.items()
                        if stat.S_ISREG(m) and p not in entries and p not in aliases)
            require(shutil.disk_usage(PARENT).free > size + size // 20 + (256 << 20),
                    "Not enough free space on the Frame. Free some up, then check again.")
            staged = tempfile.mkdtemp(prefix=PREFIX, dir=PARENT)
            st = os.lstat(staged)
            staging_id = (st.st_dev, st.st_ino)
            unpack(z, entries, folders, staged, before)
        check_version(staged, before)
        if (all(p in before and stat.S_ISDIR(before[p][0]) for p in folders)
                and all(p in before and stat.S_ISREG(before[p][0])
                        and (before[p][0] & stat.S_IXUSR) == (os.lstat(os.path.join(staged, p)).st_mode & stat.S_IXUSR)
                        and filecmp.cmp(os.path.join(ROOT, p), os.path.join(staged, p), shallow=False) for p in entries)):
            return "same"
        keep_added(entries, folders, before, aliases, staged)
        previous = identity(ROOT, before)
        record = dict(previous=previous, replace=replace, stage=os.path.basename(staged))
        os.setxattr(staged, MARKER, json.dumps(record).encode())
        os.chmod(staged, stat.S_IMODE(os.lstat(ROOT).st_mode))
        os.sync()
        require(identity(BACKUP) == replace, COLLISION)
        require(check_app() == stamp)
        require(not is_running(), "The app is running. Close it, then check again.")
        exchange(staged, ROOT)
        staging_id = None  # staged now holds the user's previous install
        # The new version is in place. Trouble with the backup mustn't look like a failed update.
        try:
            publish_backup(staged, previous, replace)
        except (OSError, SystemExit):
            return "backup-pending"
        return "updated"
    finally:
        if staging_id is not None:
            discard(staged, staging_id)
        os.close(lock)

try:
    if archive:
        result = update()
        print(json.dumps({"result": result, "notice": cleanup_notice()}))
    else:
        checked = check_app()
        record, pending = backup_record()
        previous = record["stage"] if record and identity(pending) == record["previous"] else None
        print(json.dumps({"stamp": checked, "version": checked["version"], "pending": previous}))
except SystemExit as e:
    sys.exit(str(e) + cleanup_notice())
except BlockingIOError:
    sys.exit("This app is already being updated." + cleanup_notice())
except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
    sys.exit("Couldn't finish: " + (getattr(e, "strerror", None) or type(e).__name__)
             + ". Refresh status before you try again." + cleanup_notice())
'''
BACKUP_SUFFIX = ".frame-control-backup"


def _remote(app, archive=None, sha256=None, stamp=None, timeout=60):
    params = dict(headset=app["headset"], root=app["root"], exe=app["exe"], archive=archive, sha256=sha256,
                  stamp=stamp, backup_suffix=BACKUP_SUFFIX, max_entries=frame_titles.MAX_ENTRIES,
                  max_unpacked=frame_titles.MAX_UNPACKED, version_pattern=VERSION.pattern, offered=app.get("offered"),
                  account=app["account"], appid=app["appid"], wrapper=app["wrapper"])
    script = existing.REMOTE_STEAM_PROBE + existing.REMOTE_SHORTCUT_PATHS
    script += "".join(f"{key} = {value!r}\n" for key, value in params.items()) + _REMOTE
    try:
        return json.loads(frame_android.ssh("python3 -", input=script, timeout=timeout).strip().splitlines()[-1])
    except FrameError as e:
        if archive and getattr(e, "frame_link_failed", False):
            raise frame_host.link_failure(FrameError(
                "Lost contact with the Frame. The update may have finished. Reconnect and choose Check for updates.")) from e
        raise
    except (ValueError, IndexError):
        raise FrameError("The Frame's answer couldn't be read. Refresh status before you try again.") from None


def _live(item_id, device_id, expected):
    """The import as it is on the connected Frame now, and that Frame's ID."""
    probe = existing.probe_frame()
    headset = existing._valid_headset_id(probe.get("headset_id"))
    if not headset or headset != expected:
        raise ConflictError(CHANGED)
    saved = existing.saved_items_for(headset_id=headset, device_id=device_id)
    item = next((x for x in existing.reconcile_items(saved, probe) if x["id"] == item_id), None)
    if not item:
        raise NotFoundError("That imported app is not registered for this Frame.")
    if not item.get("update"):
        raise ConflictError("Frame Control can't update this app. Use the app's own installer.")
    return item, headset


def _app(item, headset, release):
    """Where the app is, given the program's path in the publisher's ZIP."""
    exe = release["exe"]
    parts = exe.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise FrameError("This install link doesn't say which program to run. Use the app's own installer.")
    target = item["launcher"]["target"][2:]  # "~/..."
    # A matching app directory can be the archive wrapper. Otherwise keep
    # the entire relative path (e.g. bin/run.sh), including its first folder.
    names = {item["name"].casefold(), release["name"].casefold()}
    if len(names) > 1 and release["name"] != release["file"]:
        raise FrameError(f"This install link names a different app ({release['name']}). Check the link.")
    wrapped = len(parts) > 1 and parts[0].casefold() in names
    inner = "/".join(parts[1:]) if wrapped else exe
    root = target[:-len(inner) - 1] if target.endswith("/" + inner) else ""
    if not root or (wrapped and posixpath.basename(root).casefold() != parts[0].casefold()):
        raise FrameError("This install link is for a different app, or the app isn't in a folder of its own.")
    if release["name"] == release["file"] and not wrapped and not item["update"]["builtin"]:
        raise FrameError("This install link doesn't identify the app. Use the app's own installer.")
    return {"headset": headset, "root": root, "exe": inner, "wrapper": parts[0] if wrapped else None,
            "account": item["steam_account"],
            "appid": item["launcher"]["appid"]}


def check(item_id, headset_id, update_revision, link=None, device_id=None, request_id=None):
    """Compare the installed app with the publisher's latest release. Changes nothing on the Frame."""
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch("[0-9a-f]{32}", request_id)):
        raise FrameError("Invalid update request ID.")
    item, headset = _live(item_id, device_id, headset_id)
    # A second window can save a link or reimport this ID during the probe.
    # Legacy imports have no revision until the first publisher change.
    if item.get("update_revision") != update_revision:
        raise ConflictError("The imported app or publisher changed. Refresh status and check again.")
    given = manifest_url(link) if link is not None else None
    source = given or item["update"]["link"]
    if not source:
        raise FrameError("Paste the app's install link first.")
    try:
        release = frame_webinstall.plan(manifest=source)
    except frame_webinstall.WebInstallError as e:
        raise FrameError(str(e)) from e
    if not release["file"].lower().endswith(".zip") or not release["sha256"] or not release["exe"]:
        raise FrameError("This install link can't be used for updates. It needs a ZIP, its SHA-256 and the program to run.")
    app = _app(item, headset, release)
    found = _remote(app)
    tag = RELEASE_TAG.search(urlsplit(release["url"]).path)
    available = release["version"] or (tag[1] if tag else "")
    new, current = version_key(available), version_key(found["version"])
    if current and not new:
        raise FrameError("The publisher didn't give a comparable version. Use the app's own installer.")
    if new:
        app["offered"] = [*new[:3], VERSION.fullmatch(available.strip())[4]]
    revision = update_revision
    if given:
        revision = existing.save_update_link(item, given, headset, device_id, request_id=request_id)
    notice = ""
    if found["pending"]:
        path = posixpath.join("~", posixpath.dirname(app["root"]), found["pending"])
        notice = f". The backup was interrupted. The previous version is in the hidden folder {path}"
    shown = {"name": item["name"], "update_revision": revision, "current": found["version"][:64] if current else None,
             "available": available[:64] if new else None}
    if new and current and new <= current:
        same = "is up to date" if new == current else f"is newer than the publisher's latest release, {shown['available']}"
        return {**shown, "message": f"{item['name']} {shown['current']} {same}{notice}"}
    token = secrets.token_urlsafe(18)
    with _lock:
        while len(_plans) >= MAX_PLANS:
            _plans.pop(next(iter(_plans)))
        _plans[token] = {"created": time.monotonic(), "id": item_id, "device_id": device_id, "app": app,
                         "stamp": found["stamp"], "release": release, "target": item["launcher"]["target"],
                         "available": shown["available"], "revision": revision}
    return {**shown, "token": token, "folder": "~/" + app["root"], "backup": "~/" + app["root"] + BACKUP_SUFFIX,
            "host": release["host"], "size": release["size"], "source": source, "file": release["file"],
            "publisher_name": release["name"],
            "message": f"{item['name']} {shown['available'] or 'update'} is available{notice}"}


def take(token, item_id, headset_id):
    """The checked plan, once: the page can only install what it showed."""
    with _lock:
        plan = _plans.get(token) if isinstance(token, str) else None
        if not plan or plan["id"] != item_id or time.monotonic() - plan["created"] > PLAN_TTL:
            raise ConflictError("That check has expired. Check for updates again.")
        if headset_id != plan["app"]["headset"]:
            raise ConflictError(CHANGED)
        return _plans.pop(token)


def apply(plan, device_id=None, report=lambda stage, percent=None: None):
    app, release = plan["app"], plan["release"]

    def live():
        item, _ = _live(plan["id"], device_id, app["headset"])
        if (device_id != plan["device_id"] or item["launcher"]["target"] != plan["target"]
                or item["update"]["link"] != release["source"] or item.get("update_revision") != plan["revision"]):
            raise ConflictError(CHANGED)
        if item.get("running"):
            raise ConflictError("The app is running. Close it, then check again.")
        return item

    name = live()["name"]
    if _remote(app)["stamp"] != plan["stamp"]:
        raise ConflictError(CHANGED)
    archive = f".cache/frame-control-update-{secrets.token_hex(8)}.zip"
    with tempfile.TemporaryDirectory(prefix=f"{TMP_PREFIX}{os.getpid()}-") as tmp:
        report("Downloading", 0)
        try:
            path = frame_webinstall.download(
                release, tmp, progress=lambda done, total: report("Downloading", 100 * done / total if total else None))
        except frame_webinstall.WebInstallError as e:
            raise FrameError(str(e)) from e
        live()  # the download can take minutes
        report("Copying to the Frame")
        frame_android.ssh("mkdir -p ~/.cache")
        try:
            frame_android._copy(path, archive)
            report("Installing")
            with existing.publishing_update(plan["id"], plan["revision"], app["headset"], device_id):
                response = _remote(app, archive, release["sha256"], plan["stamp"], timeout=1800)
        finally:
            try:
                frame_android.ssh("rm -f ~/" + shlex.quote(archive), timeout=30)
            except FrameError:
                pass  # the result above matters more than a leftover in ~/.cache
    result, notice = response["result"], response.get("notice", "")
    if result == "same":
        return {"message": f"{name} already has this version. Nothing changed." + notice}
    kept = (f"The previous version is in {posixpath.basename(app['root'])}{BACKUP_SUFFIX}, next to it."
            if result == "updated" else "The previous version is in a hidden folder next to the app. "
            "Frame Control will try to finish the backup during the next update.")
    return {"message": f"Updated {name}{' to ' + plan['available'] if plan['available'] else ''}. {kept}" + notice}
