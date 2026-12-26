"""Prepended to app-data.py only for Installed apps, which sends code over stdin.

The backup and restore commands carry app-data.py in Windows SSH arguments.
Keep launcher repair out of those commands.
"""


def refresh_launchers():
    for folder, instance in TARGETS:
        try:
            refresh_launcher(folder, instance, LEGACY, LAUNCHER)
        except (OSError, ValueError, RecursionError):
            pass  # Busy or inconsistent installation. Leave it for the next listing.


def refresh_launcher(package, instance, legacy, launcher):
    """Replace a known stock script, never the Steam entry. Retry busy apps on a later listing."""
    import ctypes
    import fcntl
    import hashlib
    import uuid

    if not PKG_RE.fullmatch(package):
        return
    with app_directory((Path.home(), 'Applications', 'Android', package)) as directory:
        def current(name='launch.sh'):
            return os.stat(name, dir_fd=directory, follow_symlinks=False)

        size, digest = legacy
        old = current()
        if (not stat.S_ISREG(old.st_mode) or old.st_size != size or old.st_nlink != 1
                or old.st_uid != os.getuid() or old.st_mode & 0o700 != 0o700
                or not stat.S_ISREG(os.stat('app.apk', dir_fd=directory, follow_symlinks=False).st_mode)):
            return
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        meta = json.loads(installed_metadata(directory, package, instance))
        shortcut = meta.get('shortcut')
        if (type(shortcut) is not int or not 0 < shortcut <= 0xffffffff
                or os.stat('shortcut.id', dir_fd=directory, follow_symlinks=False).st_size > 10
                or read_file(directory, 'shortcut.id') != str(shortcut).encode('ascii')
                or hashlib.sha256(read_file(directory, 'launch.sh')).hexdigest() != digest):
            return
        # Stage at a unique backup name. Once exchanged, keep both names:
        # an editor with the old inode open can still write to it much later.
        backup = 'launch.sh.before-refresh-' + uuid.uuid4().hex
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        staged = True
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(launcher)
                out.flush()
                os.fchmod(fd, old.st_mode & 0o777)
                new = os.fstat(fd)
            latest = current()
            if not os.path.samestat(old, latest) or old.st_ctime_ns != latest.st_ctime_ns:
                return
            rename = getattr(ctypes.CDLL(None), 'renameat2', None)
            exchange = 2  # Linux RENAME_EXCHANGE
            if not rename:
                return
            staged = False
            if rename(directory, backup.encode(), directory, b'launch.sh', exchange):
                staged = True
                return
        finally:
            if staged:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(backup, dir_fd=directory)

        # Roll back a racing save if our replacement is still in place. A
        # second save during the rollback survives under the backup name.
        displaced = current(backup)
        if (os.path.samestat(old, displaced) and old.st_mode == displaced.st_mode
                and displaced.st_size == size and hashlib.sha256(read_file(directory, backup)).hexdigest() == digest):
            return
        if os.path.samestat(new, current()) and read_file(directory, 'launch.sh') == launcher:
            rename(directory, backup.encode(), directory, b'launch.sh', exchange)
