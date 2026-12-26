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
        temp = '.launch-' + uuid.uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        # Directory locks only coordinate our own writers. An editor can save
        # after the last stat. Exchange the names so we can inspect the exact
        # file we displaced, and never unlink an unrecognised version.
        cleanup = True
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
            cleanup = False
            if not rename or rename(directory, temp.encode(), directory, b'launch.sh', exchange):
                cleanup = True
                return
            displaced = current(temp)
            if (os.path.samestat(old, displaced) and old.st_mode == displaced.st_mode
                    and displaced.st_size == size and hashlib.sha256(read_file(directory, temp)).hexdigest() == digest):
                cleanup = True
            elif (os.path.samestat(new, current()) and read_file(directory, 'launch.sh') == launcher
                  and not rename(directory, temp.encode(), directory, b'launch.sh', exchange)):
                # A second save during rollback also survives under the temporary name.
                cleanup = os.path.samestat(new, current(temp)) and read_file(directory, temp) == launcher
        finally:
            if cleanup:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=directory)
