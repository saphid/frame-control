"""Frame-side artwork for an existing shortcut. Sent with the import probe's
Steam readers and steam_shortcuts.py (steam), over the same SSH connection.
"""
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path


def safe(path):
    if path.resolve() != path:
        sys.exit("Artwork uses a linked folder or file. Check it on the Frame first.")
    return path


def present(path):
    # Path.exists() can also return False for access errors. Only a missing
    # file means there is no original or pending write to protect.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def read(path, limit):
    safe(path)
    if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > limit:
        sys.exit("Can't save the original artwork safely. Check it in Steam first.")
    return path.read_bytes()


def write(path, data, *, verify=None):
    safe(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            # A Steam edit can land while the journal is syncing. Check
            # before publishing the pending change and calling its setter.
            if verify:
                verify()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def revision(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def folder_id(path):
    st = safe(path).lstat()
    return [st.st_dev, st.st_ino]


def shortcut_files():
    # Unlike discovery, cleanup needs every account, including files that
    # appear during the scan. Never follow a shortcut file or account link.
    files = {}
    for account in safe(Path(USERDATA)).iterdir():
        if not ACCT_RE.fullmatch(account.name):
            continue
        config = account / 'config'
        path = config / 'shortcuts.vdf'
        try:
            if not stat.S_ISDIR(account.lstat().st_mode) or not stat.S_ISDIR(config.lstat().st_mode):
                return None
            st = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_VDF_BYTES:
            return None
        files[path] = revision(st)
    return files


def verify_shortcuts(files):
    if files is not None and shortcut_files() != files:
        sys.exit("Shortcut icons changed in Steam. Let Steam finish saving and try again.")


def render(slot, image):
    source = {"images": {slot: image}, "only": slot}
    result = steam.evaluate(RENDERER + "\nrenderLibraryArtwork(" + json.dumps(source) + ")", timeout=75)
    if not result or result.get("warnings"):
        sys.exit("Steam couldn't open this image. Choose a different image.")
    ext, data = result["images"][slot]
    raw = base64.b64decode(data, validate=True)
    if ext not in ("png", "jpg") or not raw or len(raw) > steam.MAX_ART:
        sys.exit("Steam couldn't use this image. Choose a smaller one.")
    return {ext: data}


class Artwork:
    def __init__(self, job):
        if _headset_id() != job["headset"]:
            sys.exit("The Frame changed. Open artwork again.")
        self.account = job["account"]
        self.appid = job["appid"]
        self.root = safe(Path(ART_ROOT) / job["id"])
        self.grid = Path(USERDATA) / self.account / "config/grid"
        self.launcher = job["launcher"]
        self.repair_only = job["action"] == "recover"
        self.executable = os.path.expanduser(job["executable"])
        self.start_dir = os.path.expanduser(job["start_dir"])
        if "/" in self.executable and not os.path.isabs(self.executable):
            self.executable = os.path.join(self.start_dir or HOME, self.executable)
        self.package = job["package"]
        self.android = job["android"]
        self.android_folder = job["android_folder"]
        self.verified_apk = None
        target = job["target"] or ""
        self.target = os.path.join(HOME, target[2:]) if target.startswith("~/") else target
        self.identity = self.root / "launcher"
        self.pending_move = self.root / "retiring"
        self.retired_move = self.root / "retired"
        self.signature = job["signature"].encode()
        self.guard = f"""
          const id = {self.appid};
          const subscriptions = [], cachedRows = [];
          let changed = false, handedOff = false, expiry;
          function release() {{
            clearTimeout(expiry);
            for (const reg of subscriptions.splice(0)) {{
              try {{ reg.unregister(); }} catch {{}}
            }}
          }}
          async function details(id, ...fields) {{
            const cached = typeof appDetailsStore !== 'undefined' && appDetailsStore.GetAppDetails(id);
            const snapshot = row => Object.fromEntries(fields.map(key => [key, row?.[key]]));
            if (cached && fields.every(field => typeof cached[field] === 'string')) {{
              const first = snapshot(cached);
              cachedRows.push(() => {{
                const current = appDetailsStore.GetAppDetails(id);
                return fields.every(key => first[key] === current?.[key]);
              }});
              return first;
            }}
            if (typeof SteamClient === 'undefined' || typeof SteamClient.Apps?.RegisterForAppDetails !== 'function')
              return null;
            return new Promise(ok => {{
              let first;
              const timer = setTimeout(() => ok(null), 1500);
              const reg = SteamClient.Apps.RegisterForAppDetails(id, row => {{
                clearTimeout(timer);
                if (first) {{
                  if (fields.some(key => first[key] !== row?.[key])) changed = true;
                  return;
                }}
                first = snapshot(row);
                ok(first);
              }});
              if (!reg || typeof reg.unregister !== 'function') changed = true;
              else subscriptions.push(reg);
            }});
          }}
          try {{
          const repairing = {json.dumps(self.repair_only)};
          const d = repairing ? {{}} : await details(id, 'strShortcutExe', 'strShortcutStartDir', 'strLaunchOptions', ...extra);
          function check(d) {{
            if (changed || !cachedRows.every(matches => matches()))
              throw Error('A shortcut or icon changed in Steam. Check it and try again.');
            const sid = (typeof App !== 'undefined' && App?.m_strSteamID)
              || (typeof g_steamID === 'string' && g_steamID)
              || (typeof loginStore !== 'undefined' && loginStore?.accountID);
            if (![String({self.account}), '{76561197960265728 + int(self.account)}'].includes(String(sid)))
              throw Error('Check the active Steam account on the Frame.');
            if (repairing) return;
            const apps = appStore.allApps.filter(a => a.appid === id && a.app_type === 1073741824);
            if (apps.length !== 1 || !d || !d.strShortcutExe
                || JSON.stringify([d.strShortcutExe, d.strShortcutStartDir, d.strLaunchOptions,
                                   apps[0].devkit_gameid || '']) !== JSON.stringify({json.dumps(self.launcher)}))
              throw Error('Check the active Steam account and shortcut on the Frame.');
          }}
          function checkCurrent() {{
            check(d);
            if (repairing) return;
            const cached = typeof appDetailsStore !== 'undefined' && appDetailsStore.GetAppDetails(id);
            if (cached) check({{
              strShortcutExe: cached.strShortcutExe ?? d.strShortcutExe,
              strShortcutStartDir: cached.strShortcutStartDir ?? d.strShortcutStartDir,
              strLaunchOptions: cached.strLaunchOptions ?? d.strLaunchOptions
            }});
            if (cached && extra.some(field => typeof cached[field] === 'string' && cached[field] !== d[field]))
              throw Error('The icon changed in Steam. Check it and try again.');
          }}
          check(d);
        """

    def check_package(self, executable):
        resolved = os.path.realpath(executable)
        if self.android_folder:
            folder = safe(Path(ANDROID_DIR) / self.android_folder)
            if not folder.is_dir() or _android_app_root(resolved) != str(folder):
                sys.exit("The Android app changed. Refresh this app's status first.")
        apks = [path for directory in _launcher_folders(resolved, self.start_dir)
                for path in _list_apk_entries(directory, strict=True)]
        if not apks and self.android_folder and self.android_folder == self.package:
            # Import also accepts a package-named folder without an APK.
            return
        if not self.package:
            if apks:
                sys.exit("The Android app changed. Refresh this app's status first.")
            return
        if len(apks) != 1:
            sys.exit("Can't verify the Android app. Refresh this app's status first.")
        path = apks[0]
        current = (path, revision(os.lstat(path)))
        if current != self.verified_apk:
            if (_apk_meta(path) or {}).get("package") != self.package:
                sys.exit("The Android app changed. Refresh this app's status first.")
            self.verified_apk = current

    def check_target(self):
        if self.repair_only:
            return
        # Resolve again after rendering or waiting for the lock. A bare
        # command can change target via PATH just like an absolute symlink.
        executable = self.executable if "/" in self.executable else shutil.which(self.executable)
        if not executable or (self.target and os.path.realpath(executable) != self.target):
            sys.exit("The Steam shortcut changed. Refresh this app's status first.")
        if self.android:
            self.check_package(executable)

    def checked(self, expression="", timeout=20, *, icon=False, before_call=None):
        self.check_target()
        # Fetch a single complete row. A cached launcher and a freshly
        # registered icon can belong to different uses of the shortcut.
        grid_write = before_call is not None and not icon
        fields = ["strShortcutIcon"] if icon or grid_write else []
        if before_call is not None:
            # Keep uncached rows under observation across the local checks.
            # Expire without dispatch if the CDP connection disappears.
            expression = (self.ICON_ROWS if grid_write else "const liveIcons = null;") + """
            if (liveIcons?.some(([, path]) => typeof path !== 'string'))
              throw Error('Cannot verify a shortcut icon in Steam. Check it and try again.');
            const iconSnapshot = () => JSON.stringify(appStore.allApps.filter(a => a.app_type === 1073741824)
              .map(a => [a.appid, typeof appDetailsStore !== 'undefined' && appDetailsStore.GetAppDetails(a.appid)?.strShortcutIcon]));
            const icons = iconSnapshot();
            const dispatch = async () => {
              try {
                checkCurrent();
                if (iconSnapshot() !== icons) throw Error('A shortcut icon changed in Steam. Check it and try again.');
            """ + expression + """
              } finally { release(); }
            };
            dispatch.icons = liveIcons;
            dispatch.cancel = () => { changed = true; release(); };
            expiry = setTimeout(dispatch.cancel, 20000);
            handedOff = true;
            return dispatch;
            """
        return steam.evaluate("(async () => {const extra = " + json.dumps(fields) + ";" + self.guard + expression +
                              "} finally { if (!handedOff) release(); } })()", timeout=timeout, before_call=before_call)

    def icon(self, required=True):
        # shortcuts.vdf can lag behind an unsaved choice in the live client.
        path = self.checked("return typeof d.strShortcutIcon === 'string' ? d.strShortcutIcon : null;", icon=True)
        if isinstance(path, str):
            return path
        if required:
            sys.exit("Can't verify the current icon in Steam. Open the shortcut in Steam and try again.")
        return None

    def files(self, slot):
        stem = str(self.appid) + steam.GRID_FILES[steam.ASSETS[slot]]
        return {ext: safe(self.grid / (stem + "." + ext)) for ext in ("png", "jpg", "jpeg")}

    @staticmethod
    def grid_data(path):
        return base64.b64encode(read(path, steam.MAX_ART)).decode() if present(path) else None

    def current(self, slot):
        self.checked()
        return self.grid_images(slot)

    def grid_images(self, slot):
        return {ext: data for ext, path in self.files(slot).items()
                if (data := self.grid_data(path)) is not None}

    @staticmethod
    def hashes(images):
        return {ext: digest(data.encode()) for ext, data in images.items()}

    def recover_journal(self, slot, record, images=None):
        if not present(record):
            return {}
        state = json.loads(read(record, 2 * steam.MAX_ART))
        if slot == "icon":
            if state.get("pending") and images is not None and self.icon_identity(images) == state["after"]:
                # Once confirmed, choosing the previous icon again is a new
                # Steam edit. Retain the old file without claiming ownership.
                state = {"before": state["after"], "after": state["after"], **self.icon_backup(state)}
                write(record, json.dumps(state).encode())
            return state
        if state.get("clearing"):
            if not (self.current(slot) if images is None else images):
                state = {"before": {}, "after": {}, "owned": {}}
                write(record, json.dumps(state).encode())
            return state
        # A setter can finish after its reply times out, or outlive the
        # process that called it. Verify just that format under the lock.
        # Other formats may already contain a newer choice made in Steam.
        ext = state.get("awaiting") or next(iter(state.get("writing", {})), None)
        if ext:
            saved = self.grid_data(self.files(slot)[ext]) if images is None else images.get(ext)
            if saved is not None and digest(saved.encode()) == state["after"][ext]:
                if state["restoring"]:
                    state["owned"].pop(ext, None)
                else:
                    state["owned"][ext] = state["after"][ext]
                state["before"] = state["after"]
                state.pop("awaiting", None)
                state.pop("writing", None)
                write(record, json.dumps(state).encode())
        return state

    @staticmethod
    def icon_path(icon):
        if not isinstance(icon, str) or "\ufffd" in icon:
            sys.exit("Can't read a shortcut icon path. Check the icons in Steam and try again.")
        return Path(icon.strip().strip('"')).expanduser().resolve() if icon else None

    @staticmethod
    def icon_backup(state):
        return {k: state[k] for k in ("icon_copy", "icon_missing") if state.get(k)}

    def preserve_archived_icon(self, archive, path, *, create=True):
        # Keep the original path record and just the first image. Later
        # artwork at the same grid path doesn't belong to this archive.
        if present(archive / "icon.missing"):
            return True
        saved = next(archive.glob("icon-*" + path.suffix), None)
        if saved:
            self.copied_icon(archive, saved.name)
        elif not create:
            return False
        elif present(path):
            image = read(path, steam.MAX_ART)
            write(archive / ("icon-" + digest(image) + path.suffix), image)
        else:
            write(archive / "icon.missing", b"")
        return True

    @staticmethod
    def copied_icon(folder, name):
        if not re.fullmatch(r"icon-[0-9a-f]{64}\.(?:png|jpg|jpeg)", name):
            sys.exit("Check the saved shortcut icon on the Frame and try again.")
        saved = folder / name
        if saved.stem != "icon-" + digest(read(saved, steam.MAX_ART)):
            sys.exit("The saved icon changed. Check it on the Frame and try again.")
        return saved

    def detach_icon(self, folder, path, *, create):
        # Forget is local. Another client can still reset this shortcut,
        # so retain its exact path and a recoverable copy of the grid image.
        record = folder / "icon.json"
        if not present(record):
            if not create:
                return False
            # A lone original has no outstanding setter. Archive it just
            # like Keep, without inventing an override for a later import.
            archive = Path(tempfile.mkdtemp(prefix="kept-", dir=folder))
            self.preserve_archived_icon(archive, path)
            os.replace(folder / "icon.original", archive / "icon.original")
            return True
        state = json.loads(read(record, 2 * steam.MAX_ART))
        queued = state.get("pending") and state.get("restoring") and not state.get("rejected")
        if state.get("icon_copy"):
            saved = self.copied_icon(folder, state["icon_copy"])
            return not queued or state["after"][0] == str(saved)
        if state.get("icon_missing"):
            return not queued or state["after"] == [""]
        if queued or not create:
            return False
        if not present(path):
            # A later image at this path is unrelated to the saved icon.
            state["icon_missing"] = True
            write(record, json.dumps(state).encode())
            return True
        image = read(path, steam.MAX_ART)
        saved = folder / ("icon-" + digest(image) + path.suffix)
        if not present(saved):
            write(saved, image)
        self.copied_icon(folder, saved.name)
        state["icon_copy"] = saved.name
        write(record, json.dumps(state).encode())
        return True

    def saved_icons(self, grid_paths=(), *, create=False):
        paths = set()
        for folder in self.root.parent.iterdir():
            if not re.fullmatch(r"imp_[0-9a-f]{16}(?:[.][0-9a-f]{64})?", folder.name):
                continue
            archives = [p for p in safe(folder).iterdir() if p.name.startswith("kept-")]
            for source in [folder, *archives]:
                original = safe(source) / "icon.original"
                if not present(original):
                    continue
                path = self.icon_path(json.loads(read(original, steam.MAX_ART)))
                if path in grid_paths:
                    detached = self.detach_icon if source == folder else self.preserve_archived_icon
                    if detached(source, path, create=create):
                        continue
                if path:
                    paths.add(path)
        return paths

    ICON_ROWS = """
          const others = await Promise.all(appStore.allApps.filter(a => a.app_type === 1073741824 && (repairing || a.appid !== id))
            .map(async a => [a.appid, (await details(a.appid, 'strShortcutIcon'))?.strShortcutIcon ?? null]));
          checkCurrent();
          const paths = new Map([[id, d.strShortcutIcon ?? null], ...others]);
          const liveIcons = appStore.allApps.filter(a => a.app_type === 1073741824).map(a => {
            const path = paths.get(a.appid);
            const cached = typeof appDetailsStore !== 'undefined' && appDetailsStore.GetAppDetails(a.appid);
            if (typeof cached?.strShortcutIcon === 'string' && cached.strShortcutIcon !== path)
              throw Error('A shortcut icon changed in Steam. Check it and try again.');
            return [a.appid, path ?? null];
          });
    """

    def steam_icons(self, live):
        # Steam may still be saving a shortcut. Check both the saved paths
        # across accounts and the paths the live client can already see.
        if live is None:
            live = self.checked(self.ICON_ROWS + "return liveIcons;", icon=True)
        self.check_target()
        icons = [icon for _, icon in live]
        try:
            files = shortcut_files()
            if not files or self.grid.parent / 'shortcuts.vdf' not in files or None in icons:
                return None, None
            for path, expected in files.items():
                with path.open('rb') as source:
                    if revision(os.fstat(source.fileno())) != expected:
                        return None, None
                    data = _parse_vdf(source.read(MAX_VDF_BYTES + 1), strict=True)
                if set(data) != {'shortcuts'} or not isinstance(data['shortcuts'], dict):
                    return None, None
                for row in data['shortcuts'].values():
                    if not isinstance(row, dict):
                        return None, None
                    icons.append(row.get('icon', ''))
        except (OSError, ValueError):
            return None, None
        paths = {path for icon in icons if (path := self.icon_path(icon))}
        verify_shortcuts(files)
        return paths, files

    def referenced_icons(self, grid_paths=(), live=None):
        saved = self.saved_icons()
        if saved.intersection(grid_paths):
            # Leave backups alone if Steam already uses the image.
            paths, files = self.steam_icons(live)
            if paths is None or paths.intersection(grid_paths):
                return paths, files
            saved = self.saved_icons(grid_paths, create=True)
        # An icon can be selected while its backup and journal sync. Read
        # VDF and live paths last. Prepared setters keep watching their
        # supplied live rows through dispatch.
        paths, files = self.steam_icons(live)
        return (None if paths is None else paths | saved), files

    def protect_icons(self, paths, live=None):
        if not paths:
            return
        icons, files = self.referenced_icons(paths, live)
        if icons is None:
            sys.exit("Can't check shortcut icons. Let Steam save its shortcuts and try again.")
        if paths.intersection(icons):
            sys.exit("A shortcut icon uses this file. Choose another icon in Steam and try again.")
        return files

    @staticmethod
    def image_revisions(paths):
        return {p.name: list(revision(p.lstat())) for p in paths if present(safe(p))}

    def keep_grid_edits(self, slot, before, current):
        # Even a newly written copy of the same image belongs to Steam.
        # Only unchanged overrides remain ours to remove on Reset.
        files = self.files(slot)
        record = self.root / (slot + '.json')
        owned = json.loads(read(record, 2 * steam.MAX_ART)).get('owned', {})
        owned = {ext: value for ext, value in owned.items() if files[ext].name in current
                 and current[files[ext].name] == before.get(files[ext].name)}
        write(record, json.dumps({'owned': owned}).encode())

    def recover_grid_move(self, path, slot, images):
        files = self.files(slot)
        others = [p for p in files.values() if p != path]
        before = {name: rev for name, rev in images.items() if name != path.name}
        current = self.image_revisions(others)
        if current == before and not self.repair_only:
            return True

        # Steam may have cleared the entire slot or selected another format
        # after the move. A rollback must not hide that choice. A different
        # launcher can only get the file back to repair an existing icon.
        restore = False

        def inspect(live=None):
            nonlocal restore
            # A verified copy no longer needs its original path. Only inspect
            # backups here: the staged path would look like a missing icon.
            saved = self.saved_icons({path})
            icons, shortcuts = self.steam_icons(live)
            if icons is None:
                sys.exit("Can't check shortcut icons. Let Steam save its shortcuts and try again.")
            restore = path in icons or path in saved
            if restore and current != before:
                sys.exit("A shortcut icon needs the previous artwork. Choose another icon in Steam and try again.")
            if current != before:
                self.keep_grid_edits(slot, before, current)
            verify_shortcuts(shortcuts)

        self.checked(before_call=inspect)
        if current != self.image_revisions(others):
            sys.exit("The artwork changed in Steam. Check it and try again.")
        return restore

    def recover_move(self):
        pending = present(self.pending_move)
        record = self.pending_move if pending else self.retired_move
        if not present(record):
            return
        # Only accept a staging directory beside this shortcut's own image.
        # Never take an absolute path from a saved move.
        move = json.loads(read(record, 2048))
        name, directory = move['image'], move['directory']
        if (not re.fullmatch(r'\.frame-art-[0-9a-f]{32}', directory) or not self.signature
                or read(self.identity, 64) != self.signature or move['signature'] != self.signature.decode()):
            sys.exit("Can't verify the saved artwork. Check it on the Frame.")
        slot = None
        if re.fullmatch(r'[0-9a-f]{64}\.png', name):
            path = self.root / name
        else:
            stem, _, ext = name.rpartition('.')
            slot = next((key for key, kind in steam.ASSETS.items() if kind in steam.GRID_FILES
                         and stem == str(self.appid) + steam.GRID_FILES[kind]), None)
            if not slot or ext not in ('png', 'jpg', 'jpeg'):
                sys.exit("Can't verify the saved artwork. Check it on the Frame.")
            path = self.grid / name
        staged = safe(path.parent / directory / name)
        if present(staged.parent) and 'folder' in move and folder_id(staged.parent) != move['folder']:
            sys.exit("Can't verify the saved artwork. Check it on the Frame.")
        if pending and present(staged):
            st = staged.lstat()
            changed = list(revision(st))[:-1] != move['images'][name][:-1]
            if not stat.S_ISREG(st.st_mode) or (changed and (not slot or 'folder' not in move)):
                sys.exit("Can't recover the saved artwork. Check it on the Frame.")
            if changed:
                # A Steam save won the race with rename. This image is never
                # ours to retire, even if rollback itself needs a retry.
                if st.st_nlink != 1 and not (present(safe(path)) and staged.samefile(path)):
                    sys.exit("Can't recover the saved artwork. Check it on the Frame.")
                others = [p for p in self.files(slot).values() if p != path]
                self.keep_grid_edits(slot, move['images'], self.image_revisions(others))
            # Link without replacing a newer Steam image. A previous worker
            # may also have stopped between this link and the unlink below.
            restore = not slot or present(safe(path)) or self.recover_grid_move(path, slot, move['images'])
            if restore:
                try:
                    os.link(staged, safe(path), follow_symlinks=False)
                except FileExistsError:
                    if not path.is_file():
                        raise
                    restore = staged.samefile(path)
            if not restore:
                if changed:
                    # A second edit or a changed launcher wins the visible
                    # path. Keep the displaced save with the other backups.
                    archive = Path(tempfile.mkdtemp(prefix='kept-', dir=self.root))
                    write(archive / name, read(staged, steam.MAX_ART))
                record = record.rename(self.retired_move)
        elif pending and not present(safe(path)):
            sys.exit("Can't find the image being restored. Check the artwork on the Frame and try again.")
        staged.unlink(missing_ok=True)
        if present(staged.parent):
            staged.parent.rmdir()
        record.unlink()

    def retire_local(self, path, paths, verify):
        # Keep Steam watching the launcher and icons through the final disk
        # scans. Move the file aside reversibly before asking Steam to confirm.
        def prepare(icons=None):
            nonlocal staged
            images = self.image_revisions(paths)
            files = verify(icons)
            if files is None:
                return  # Keep an unverified managed icon.

            directory = '.frame-art-' + os.urandom(16).hex()
            staged = path.parent / directory / path.name
            staged.parent.mkdir(mode=0o700)
            folder = folder_id(staged.parent)
            move = {'image': path.name, 'directory': directory, 'folder': folder, 'images': images,
                    'signature': self.signature.decode()}

            def verify_move():
                self.check_target()
                if (path.name not in images or images != self.image_revisions(paths)
                        or folder_id(staged.parent) != folder or present(staged)):
                    sys.exit("The artwork changed in Steam. Check it and try again.")

            try:
                write(self.pending_move, json.dumps(move).encode(), verify=verify_move)
            except BaseException:
                if present(staged.parent) and folder_id(staged.parent) == folder:
                    staged.parent.rmdir()
                raise
            try:
                path.rename(staged)
            except FileNotFoundError:
                # Only this worker knows the rename never took place. On a
                # later visit missing staging may mean an unavailable backup.
                if not present(staged) and folder_id(staged.parent) == folder:
                    self.pending_move.rename(self.retired_move)
                    sys.exit("The artwork changed in Steam. Check it and try again.")
                raise
            # Renaming changes ctime. The other fields must still match.
            if list(revision(staged.lstat()))[:-1] != images[path.name][:-1]:
                sys.exit("The artwork changed in Steam. Check it and try again.")
            verify_shortcuts(files)

        staged = None
        try:
            self.checked(before_call=prepare)
        except BaseException:
            self.recover_move()
            raise
        else:
            if staged is not None:
                # A stop during cleanup must be distinguishable from a
                # missing staging directory before Steam's confirmation.
                self.pending_move.rename(self.retired_move)
                staged.unlink()
                staged.parent.rmdir()
                self.retired_move.unlink()

    def verify_grid(self, slot, live):
        self.check_target()
        if self.hashes(self.grid_images(slot)) != live:
            sys.exit("The artwork changed in Steam. Check it and try again.")

    def change_grid(self, slot, record, state, before, after, restoring):
        live = self.hashes(before)
        owned = state.get("owned", {})
        known = [state.get("before"), state.get("after")]
        # Only a prefix observed at a normal reply is eligible for repair.
        # Its writer may still be open, so detach it before writing again.
        fragment_ext = state.get("awaiting") or next(iter(state.get("writing", {})), None)
        if state.get("clearing") or fragment_ext:
            if not fragment_ext or not state.get("fragment") or live.get(fragment_ext) != state["fragment"]:
                sys.exit("Steam didn't finish saving the artwork. Wait and open artwork again.")
            owned[fragment_ext] = live[fragment_ext]
            known.append({**state["before"], fragment_ext: live[fragment_ext]})
        files = self.files(slot)

        def verify_live(paths, icons):
            shortcuts = self.protect_icons(paths, icons)
            self.verify_grid(slot, live)
            verify_shortcuts(shortcuts)
            return shortcuts

        def retire(path):
            self.retire_local(path, files.values(), lambda icons: verify_live({path}, icons))

        if state and live not in known:
            if not restoring:
                sys.exit("The artwork changed in Steam. Reset to Auto to keep that change, then try again.")
            # Steam may have added a newer format alongside an older override.
            for ext, path in files.items():
                if ext in live and live[ext] == owned.get(ext):
                    retire(path)
                    del live[ext]
            return

        kind = steam.ASSETS[slot]
        # Journal each transition before touching Steam. Either side is a
        # valid retry point, including mixed original/override formats.
        def checkpoint(next_live, awaiting=None, clearing=False, fragment=None, verify=None):
            write(record, json.dumps({"owned": owned, "before": live, "after": next_live, "clearing": clearing,
                                      "awaiting": awaiting, "fragment": fragment, "restoring": restoring,
                                      "attempt": os.urandom(16).hex()}).encode(), verify=verify)

        for ext, data in after.items():
            if before.get(ext) == data:
                continue
            if ext == fragment_ext:
                # A late write through the original handle must never reach
                # the restored file, even when Steam truncates it in place.
                def detach(icons=None):
                    write(files[ext], base64.b64decode(before[ext]), verify=lambda: verify_live({files[ext]}, icons))

                self.checked(before_call=detach)
            next_live = {**live, ext: digest(data.encode())}
            pending = returned = False

            def prepare_set(icons=None):
                nonlocal pending
                checkpoint(next_live, awaiting=ext, verify=lambda: verify_live({files[ext]}, icons))
                pending = True

            try:
                self.checked(f"await SteamClient.Apps.SetCustomArtworkForApp(id, {json.dumps(data)}, "
                             f"{json.dumps(ext)}, {kind});", timeout=60, before_call=prepare_set)
                returned = True
                if self.hashes(self.current(slot)) != next_live:
                    sys.exit("Steam hasn't saved the artwork. Check it on the Frame and try again.")
            except (SystemExit, OSError, EOFError, ValueError) as error:
                if not pending:
                    raise
                # An explicit rejection before the setter returned can be
                # retried. A lost reply or delayed save remains in flight.
                saved = self.grid_data(files[ext])
                if isinstance(error, SystemExit) and not returned and saved == before.get(ext):
                    checkpoint(live)
                elif (returned and saved is not None and saved not in (data, before.get(ext))
                      and base64.b64decode(data).startswith(base64.b64decode(saved))):
                    checkpoint(next_live, awaiting=ext, fragment=digest(saved.encode()))
                else:
                    self.recover_journal(slot, record, {ext: saved})
                raise
            live = next_live
            if not restoring:
                owned[ext] = live[ext]
        if not after and before:
            pending = False

            def prepare_clear(icons=None):
                nonlocal pending
                checkpoint({}, clearing=True, verify=lambda: verify_live(set(files.values()), icons))
                pending = True

            try:
                self.checked(f"await SteamClient.Apps.ClearCustomArtworkForApp(id, {kind});", before_call=prepare_clear)
            except SystemExit:
                if pending:
                    checkpoint(live)
                raise
        elif after:
            # Steam leaves PNG and JPEG side by side. Retire old variants
            # only after confirming their replacement and their own bytes.
            for ext in before.keys() - after.keys():
                next_live = live.copy()
                del next_live[ext]
                checkpoint(next_live)
                retire(files[ext])
                live = next_live
        if self.current(slot) != after:
            sys.exit("Steam hasn't saved the artwork. Check it on the Frame and try again.")
        if not restoring:
            owned = live
            checkpoint(live)

    def icon_identity(self, value):
        # Steam sometimes quotes a path. Keep the exact original separately.
        path = Path(value.strip().strip('"')).resolve() if value else None
        if path and path.parent == self.root and path.is_file():
            return [str(path), digest(read(path, steam.MAX_ART))]
        return [str(path) if path else ""]

    def change_icon(self, record, state, before, after, restoring):
        # Keep can make a managed PNG the original for the next cycle.
        original = json.loads(read(self.root / "icon.original", steam.MAX_ART))
        protected = self.icon_identity(original)[0]
        live = self.icon_identity(before)
        known = [state.get("before"), state.get("after")]
        backup = self.icon_backup(state)
        copy = state.get("icon_copy")
        if restoring:
            if state.get("icon_missing"):
                # Restore the absence of an icon, never a new image that
                # happens to occupy the original grid path.
                after = ""
            elif copy:
                saved = self.copied_icon(self.root, copy)
                path = self.icon_path(original)
                if not present(path) or read(path, steam.MAX_ART) != read(saved, steam.MAX_ART):
                    after = str(saved)
            requested = self.icon_identity(after)
        else:
            raw = base64.b64decode(after["png"])
            checksum = digest(raw)
            path = self.root / (checksum + ".png")
            requested = [str(path), checksum]
        if state.get("pending"):
            if live != known[0]:
                sys.exit("The icon changed before Steam confirmed it. Open artwork again to keep it.")
            # Even a successful retry can leave the first setter queued.
            # Only retry an explicit rejection, with the same target.
            if not state.get("rejected"):
                sys.exit("Steam hasn't confirmed the icon. Wait and open artwork again.")
            # A rejected restore never queued the old path. If another
            # shortcut has reused it, retry with the verified copy instead.
            detached = restoring and state.get("restoring") and backup
            if requested != known[1] and not detached:
                if state.get("restoring"):
                    sys.exit("The icon reset hasn't finished. Try Reset to Auto again.")
                sys.exit("Steam hasn't confirmed the icon. Retry the same image, then reset if needed.")
        if state and live not in known:
            if not restoring:
                sys.exit("The artwork changed in Steam. Reset to Auto to keep that change, then try again.")
            after = before
        elif not restoring:
            if present(path):
                if read(path, steam.MAX_ART) != raw:
                    sys.exit("The icon file changed on the Frame. Check it in Steam first.")
            else:
                write(path, raw)
            after = str(path)
        target = self.icon_identity(after)
        if restoring and target[0] == protected and Path(ART_ROOT) in Path(protected).parents:
            if not Path(protected).is_file():
                sys.exit("The saved icon is missing. Restore its file on the Frame and try again.")
        if before != after:
            def verify_icon():
                if self.icon_identity(self.icon()) != live:
                    sys.exit("The icon changed in Steam. Check it and try again.")

            pending = {"before": live, "after": target, "pending": True, "restoring": restoring, **backup,
                       "attempt": os.urandom(16).hex()}

            def prepare_icon(_icons=None):
                self.check_target()
                if self.icon_identity(before) != live or self.icon_identity(after) != target:
                    sys.exit("The icon changed in Steam. Check it and try again.")

            write(record, json.dumps(pending).encode(), verify=verify_icon)
            try:
                self.checked(f"if (d.strShortcutIcon !== {json.dumps(before)}) "
                             "throw Error('The icon changed in Steam. Check it and try again.');"
                             "SteamClient.Apps.SetShortcutIcon(id, " + json.dumps(after) + ");", icon=True, before_call=prepare_icon)
            except SystemExit:
                write(record, json.dumps({**pending, "rejected": True}).encode())
                raise
            for _ in range(20):
                if self.icon() == after:
                    break
                time.sleep(.15)
            else:
                sys.exit("Steam hasn't saved the new icon. Check the shortcut and try again.")
        if self.icon_identity(self.icon()) != target:
            sys.exit("The icon changed in Steam. Check it and try again.")
        for entry in known:
            if entry and len(entry) == 2 and entry[0] not in (target[0], protected):
                path = Path(entry[0])
                if path.parent == self.root and path.name == entry[1] + ".png" and path.is_file():
                    def unused(live):
                        icons, files = self.referenced_icons(live=live)
                        if icons is not None and path not in icons and digest(read(path, steam.MAX_ART)) == entry[1]:
                            return files

                    self.retire_local(path, [path], unused)
        if not restoring:
            write(record, json.dumps({"before": target, "after": target, **backup}).encode())

    def change(self, slot, image=None):
        original = self.root / (slot + ".original")
        record = self.root / (slot + ".json")
        if present(record) and not present(original):
            sys.exit("The original artwork is missing. Check the saved artwork on the Frame.")
        restoring = image is None
        # Every Steam write has a journal. A lone backup means the first
        # write never started or the previous reset finished its Steam work.
        if not present(record) and present(original):
            if not restoring:
                sys.exit("Reset to Auto to finish the last change, then try again.")
            original.unlink()
            return
        if restoring and not present(original):
            return
        before = self.icon() if slot == "icon" else self.current(slot)
        state = self.recover_journal(slot, record, before)
        after = json.loads(read(original, 5 * steam.MAX_ART)) if restoring else image
        if slot != "icon" and not restoring:
            # Check the outgoing format before creating its replacement or
            # the first backup. Repeat the check at each mutation below.
            files = self.files(slot)
            self.protect_icons({path for ext, path in files.items() if before.get(ext) != after.get(ext)})
            self.verify_grid(slot, self.hashes(before))
        if not present(original):
            write(original, json.dumps(before).encode())
        if slot == "icon":
            self.change_icon(record, state, before, after, restoring)
        else:
            self.change_grid(slot, record, state, before, after, restoring)
        if restoring:
            if slot == "icon" and state.get("icon_missing"):
                archive = Path(tempfile.mkdtemp(prefix="kept-", dir=self.root))
                write(archive / "icon.missing", b"")
                write(archive / original.name, read(original, steam.MAX_ART))
            record.unlink(missing_ok=True)
            original.unlink()

    def keep_revision(self, slot, state, current):
        # Bind confirmation to this particular attempt and all formats, even
        # if two interrupted uploads used the same source and destination.
        if slot == "icon":
            pair = self.icon_preview(current)
            revision = [current, digest(read(pair[1], steam.MAX_ART)) if pair else None]
        else:
            revision = self.hashes(self.current(slot) if current is None else current)
        return digest(json.dumps([slot, state, revision], sort_keys=True).encode())

    def keep_current(self, slot, revision):
        record = self.root / (slot + ".json")
        original = self.root / (slot + ".original")
        current = self.icon() if slot == "icon" else self.current(slot)
        state = self.recover_journal(slot, record, current)
        if not self.can_keep(state, current) or self.keep_revision(slot, state, current) != revision:
            sys.exit("The artwork status changed. Open artwork again.")
        # Keep the first backup even across a later upload and reset. Leave
        # managed icons in place in case Steam still references their paths.
        saved = read(original, 5 * steam.MAX_ART)
        archive = Path(tempfile.mkdtemp(prefix="kept-", dir=self.root))
        write(archive / original.name, saved)
        if slot == "icon" and state.get("icon_missing"):
            write(archive / "icon.missing", b"")
        if slot == "icon" and state.get("icon_copy"):
            copy = self.copied_icon(self.root, state["icon_copy"])
            write(archive / copy.name, read(copy, steam.MAX_ART))
        record.unlink()
        original.unlink()

    def can_keep(self, state, current):
        if state.get("pending"):
            return current is not None and (not state.get("rejected") or self.icon_identity(current) != state["before"])
        return bool(state.get("writing") or state.get("awaiting") or state.get("clearing"))

    def preview(self, slot, info=None):
        current = self.icon(required=False) if slot == "icon" else None
        state = self.recover_journal(slot, self.root / (slot + ".json"), current)
        if info is not None and self.can_keep(state, current):
            info["can_keep"] = True
            info["keep_revision"] = self.keep_revision(slot, state, current)
        if slot == "icon":
            return self.icon_preview(current)
        return next(((ext, path) for ext, path in self.files(slot).items() if path.is_file()), None)

    @staticmethod
    def icon_preview(current):
        if not current:
            return None
        path = Path(current.strip('"'))
        if not path.is_absolute() or not _inside_home(str(path)) or not path.is_file() or path.resolve() != path:
            return None
        ext = path.suffix.lower().lstrip(".")
        if ext not in ("png", "jpg", "jpeg", "gif") or path.stat().st_size > steam.MAX_ART:
            return None
        return ext, path

    def run(self, job):
        action, slot = job["action"], job["slot"]
        # Under the same lock as retire_local, before a missing image can be
        # mistaken for a later Steam edit and its backup discarded.
        moving = present(self.pending_move) or present(self.retired_move)
        if self.repair_only and not moving:
            return
        if present(self.identity) and read(self.identity, 64) != self.signature:
            sys.exit("The Steam shortcut changed. Refresh this app's status first.")
        if present(self.root) and any(p.suffix == ".original" for p in self.root.iterdir()) and not present(self.identity):
            sys.exit("Can't verify the original shortcut. Check the saved artwork on the Frame.")
        if moving:
            self.checked()
            self.recover_move()
        if self.repair_only:
            return
        image = render(slot, job["image"]) if action == "set" else None
        self.checked()
        if action == "image":
            pair = self.preview(slot)
            return base64.b64encode(read(pair[1], steam.MAX_ART)).decode() if pair else None
        if action == "set":
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not present(self.identity):
                write(self.identity, self.signature)
            self.change(slot, image)
        if action == "keep":
            self.keep_current(slot, job["keep_revision"])
        if action in ("reset", "remove") and present(self.root):
            for key in ([slot] if slot else steam.ASSETS):
                self.change(key)
            if not any(p.suffix == ".original" for p in self.root.iterdir()):
                self.identity.unlink(missing_ok=True)
            if not any(self.root.iterdir()):
                self.root.rmdir()
        if action == "remove":
            return
        result = {}
        for key in steam.ASSETS:
            info = {"source": "custom" if present(self.root / (key + ".original")) else "auto"}
            pair = self.preview(key, info)
            info["has_image"] = bool(pair)
            if pair:
                ext, path = pair
                st = path.stat()
                info.update(ext=ext, size_bytes=st.st_size, mtime=st.st_mtime_ns)
            result[key] = info
        return result


def imported_artwork(job):
    # Serialize across desktop, phone and on-headset servers without creating a
    # lock file during a read-only visit.
    lock = os.open(HOME, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return Artwork(job).run(job)
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        sys.exit("Couldn't read or save the artwork. Check the files and free space on the Frame.")
    finally:
        os.close(lock)
