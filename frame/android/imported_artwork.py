"""Frame-side artwork for an existing shortcut. Sent with the import probe's
Steam readers and steam_shortcuts.py (steam), over the same SSH connection.
"""
import base64
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path


def safe(path):
    if path.resolve() != path:
        sys.exit("Artwork uses a linked folder or file. Check it on the Frame first.")
    return path


def read(path, limit):
    safe(path)
    if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > limit:
        sys.exit("Can't save the original artwork safely. Check it in Steam first.")
    return path.read_bytes()


def write(path, data):
    safe(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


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
        self.identity = self.root / "launcher"
        self.signature = job["signature"].encode()
        if self.identity.exists() and read(self.identity, 64) != self.signature:
            sys.exit("The Steam shortcut changed. Refresh this app's status first.")
        if self.root.exists() and any(self.root.glob("*.original")) and not self.identity.exists():
            sys.exit("Can't verify the original shortcut. Check the saved artwork on the Frame.")
        self.guard = f"""
          const id = {self.appid};
          let d = typeof appDetailsStore !== 'undefined' && appDetailsStore.GetAppDetails(id);
          if (!d && typeof SteamClient.Apps.RegisterForAppDetails === 'function') {{
            d = await new Promise(ok => {{
              let reg;
              const timer = setTimeout(() => {{ reg?.unregister(); ok(null); }}, 1500);
              reg = SteamClient.Apps.RegisterForAppDetails(id, x => {{
                clearTimeout(timer); setTimeout(() => reg?.unregister()); ok(x);
              }});
            }});
          }}
          const sid = (typeof App !== 'undefined' && App?.m_strSteamID)
            || (typeof g_steamID === 'string' && g_steamID)
            || (typeof loginStore !== 'undefined' && loginStore?.accountID);
          const apps = appStore.allApps.filter(a => a.appid === id && a.app_type === 1073741824);
          if (![String({self.account}), '{76561197960265728 + int(self.account)}'].includes(String(sid))
              || apps.length !== 1 || !d || !d.strShortcutExe
              || JSON.stringify([d.strShortcutExe, d.strShortcutStartDir || '', d.strLaunchOptions || '',
                                 apps[0].devkit_gameid || '']) !== JSON.stringify({json.dumps(self.launcher)}))
            throw Error('Check the active Steam account and shortcut on the Frame.');
        """

    def checked(self, expression="", timeout=20):
        return steam.evaluate("(async () => {" + self.guard + expression + "})()", timeout=timeout)

    def icon(self, required=True):
        # Some clients expose the path live. icon_data on the overview is
        # image data, not the path needed by SetShortcutIcon.
        path = self.checked("return typeof d.strShortcutIcon === 'string' ? d.strShortcutIcon : null;")
        self.icon_from_vdf = not isinstance(path, str)
        if isinstance(path, str):
            return path
        rows = [s for s in _read_vdf_accounts(include_icon=True)[1].get(self.account, []) if s["appid"] == self.appid]
        if (len(rows) == 1 and isinstance(rows[0]["icon"], str) and "\ufffd" not in rows[0]["icon"]
                and [rows[0][k] for k in ("exe", "start_dir", "launch_options", "devkit_gameid")] == self.launcher):
            return rows[0]["icon"]
        if required:
            sys.exit("Steam hasn't saved the shortcut icon yet. Try again in a moment.")
        return ""

    def files(self, slot):
        stem = str(self.appid) + steam.GRID_FILES[steam.ASSETS[slot]]
        return {ext: safe(self.grid / (stem + "." + ext)) for ext in ("png", "jpg", "jpeg")}

    @staticmethod
    def grid_data(path):
        # Only a missing file counts as an empty slot. Permission and link
        # errors must leave the pending write and original available.
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        return base64.b64encode(read(path, steam.MAX_ART)).decode()

    def current(self, slot):
        self.checked()
        return {ext: data for ext, path in self.files(slot).items()
                if (data := self.grid_data(path)) is not None}

    @staticmethod
    def hashes(images):
        return {ext: digest(data.encode()) for ext, data in images.items()}

    def recover_journal(self, slot, record, images=None):
        if not record.exists():
            return {}
        state = json.loads(read(record, 2 * steam.MAX_ART))
        if slot == "icon":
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

    def change_grid(self, slot, record, state, before, after, restoring):
        live = self.hashes(before)
        owned = state.get("owned", {})
        known = [state.get("before"), state.get("after")]
        # The last setter may have stopped mid-write. Only a byte-for-byte
        # prefix of that attempt can be repaired automatically.
        for ext, data in state.get("writing", {}).items():
            if live.get(ext) not in [step.get(ext) for step in known]:
                if ext not in before or not base64.b64decode(data).startswith(base64.b64decode(before[ext])):
                    sys.exit("Steam didn't finish saving the artwork. Check it in Steam before trying again.")
                known.append({**state["before"], ext: live[ext]})
        files = self.files(slot)
        if state and live not in known:
            if not restoring:
                sys.exit("The artwork changed in Steam. Reset to Auto to keep that change, then try again.")
            # Steam may have added a newer format alongside an older override.
            for ext, path in files.items():
                if ext in live and live[ext] == owned.get(ext):
                    self.checked()
                    if read(path, steam.MAX_ART) == base64.b64decode(before[ext]):
                        path.unlink()
            return

        kind = steam.ASSETS[slot]
        # Journal each transition before touching Steam. Either side is a
        # valid retry point, including mixed original/override formats.
        def checkpoint(next_live, writing=None, awaiting=None):
            write(record, json.dumps({"owned": owned, "before": live, "after": next_live,
                                      "writing": writing or {}, "awaiting": awaiting, "restoring": restoring}).encode())

        for ext, data in after.items():
            if before.get(ext) == data:
                continue
            if self.hashes(self.current(slot)) != live:
                sys.exit("The artwork changed in Steam. Check it and try again.")
            next_live = {**live, ext: digest(data.encode())}
            checkpoint(next_live, {ext: data})
            try:
                self.checked(f"await SteamClient.Apps.SetCustomArtworkForApp(id, {json.dumps(data)}, "
                             f"{json.dumps(ext)}, {kind});", timeout=60)
                if self.hashes(self.current(slot)) != next_live:
                    sys.exit("Steam hasn't saved the artwork. Check it on the Frame and try again.")
            except (SystemExit, OSError, EOFError, ValueError):
                # For an unchanged destination retain the attempted digest
                # without treating a later unrelated edit as a partial write.
                saved = self.grid_data(files[ext])
                if saved == before.get(ext):
                    checkpoint(next_live, awaiting=ext)
                else:
                    self.recover_journal(slot, record, {ext: saved})
                raise
            live = next_live
            if not restoring:
                owned[ext] = live[ext]
        if not after and before:
            checkpoint({})
            if self.current(slot) != before:
                sys.exit("The artwork changed in Steam. Check it and try again.")
            self.checked(f"await SteamClient.Apps.ClearCustomArtworkForApp(id, {kind});")
        elif after:
            # Steam leaves PNG and JPEG side by side. Retire old variants
            # only after confirming their replacement and their own bytes.
            for ext in before.keys() - after.keys():
                next_live = live.copy()
                del next_live[ext]
                checkpoint(next_live)
                self.checked()
                if read(files[ext], steam.MAX_ART) != base64.b64decode(before[ext]):
                    sys.exit("The artwork changed in Steam. Check it and try again.")
                files[ext].unlink()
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
        live = self.icon_identity(before)
        known = [state.get("before"), state.get("after")]
        if restoring:
            requested = self.icon_identity(after)
        else:
            raw = base64.b64decode(after["png"])
            checksum = digest(raw)
            path = self.root / (checksum + ".png")
            requested = [str(path), checksum]
        if state.get("pending") and self.icon_from_vdf and live == known[0] and live != known[1]:
            # Steam may still save the pending path. Only repeat that same
            # setter, keeping its file until the shortcut confirms the change.
            if requested != known[1]:
                if state.get("restoring"):
                    sys.exit("The icon reset hasn't finished. Try Reset to Auto again.")
                sys.exit("Steam hasn't confirmed the icon. Retry the same image, then reset if needed.")
        if state and live not in known:
            if not restoring:
                sys.exit("The artwork changed in Steam. Reset to Auto to keep that change, then try again.")
            after = before
        elif not restoring:
            if path.exists():
                if read(path, steam.MAX_ART) != raw:
                    sys.exit("The icon file changed on the Frame. Check it in Steam first.")
            else:
                write(path, raw)
            after = str(path)
        target = self.icon_identity(after)
        if before != after:
            write(record, json.dumps({"before": live, "after": target, "pending": True,
                                      "restoring": restoring}).encode())
            self.checked("SteamClient.Apps.SetShortcutIcon(id, " + json.dumps(after) + ");")
            for _ in range(20):
                if self.icon() == after:
                    break
                time.sleep(.15)
            else:
                sys.exit("Steam hasn't saved the new icon. Check the shortcut and try again.")
        if self.icon_identity(self.icon()) != target:
            sys.exit("The icon changed in Steam. Check it and try again.")
        for entry in known:
            if entry and len(entry) == 2 and entry[0] != target[0]:
                path = Path(entry[0])
                if (path.parent == self.root and path.name == entry[1] + ".png" and path.is_file()
                        and digest(read(path, steam.MAX_ART)) == entry[1]):
                    path.unlink()
        if not restoring:
            write(record, json.dumps({"before": target, "after": target}).encode())

    def change(self, slot, image=None):
        original = self.root / (slot + ".original")
        record = self.root / (slot + ".json")
        if record.exists() and not original.exists():
            sys.exit("The original artwork is missing. Check the saved artwork on the Frame.")
        restoring = image is None
        # Every Steam write has a journal. A lone backup means the first
        # write never started or the previous reset finished its Steam work.
        if not record.exists() and original.exists():
            if not restoring:
                sys.exit("Reset to Auto to finish the last change, then try again.")
            original.unlink()
            return
        if restoring and not original.exists():
            return
        before = self.icon() if slot == "icon" else self.current(slot)
        state = self.recover_journal(slot, record, before)
        if not original.exists():
            write(original, json.dumps(before).encode())
        after = json.loads(read(original, 5 * steam.MAX_ART)) if restoring else image
        if slot == "icon":
            self.change_icon(record, state, before, after, restoring)
        else:
            self.change_grid(slot, record, state, before, after, restoring)
        if restoring:
            record.unlink(missing_ok=True)
            original.unlink()

    def preview(self, slot):
        if slot == "icon":
            path = Path(self.icon(required=False).strip('"'))
            if not path.is_absolute() or not _inside_home(str(path)) or not path.is_file() or path.resolve() != path:
                return None
            ext = path.suffix.lower().lstrip(".")
            if ext not in ("png", "jpg", "jpeg", "gif") or path.stat().st_size > steam.MAX_ART:
                return None
        else:
            self.recover_journal(slot, self.root / (slot + ".json"))
            for ext, path in self.files(slot).items():
                if path.is_file():
                    break
            else:
                return None
        return ext, path

    def run(self, job):
        action, slot = job["action"], job["slot"]
        image = render(slot, job["image"]) if action == "set" else None
        self.checked()
        if action == "image":
            pair = self.preview(slot)
            return base64.b64encode(read(pair[1], steam.MAX_ART)).decode() if pair else None
        if action == "set":
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.identity.exists():
                write(self.identity, self.signature)
            self.change(slot, image)
        if action in ("reset", "remove") and self.root.exists():
            for key in ([slot] if slot else steam.ASSETS):
                self.change(key)
            if not any(self.root.glob("*.original")):
                self.identity.unlink(missing_ok=True)
            if not any(self.root.iterdir()):
                self.root.rmdir()
        if action == "remove":
            return
        result = {}
        for key in steam.ASSETS:
            pair = self.preview(key)
            info = {"source": "custom" if (self.root / (key + ".original")).exists() else "auto",
                    "has_image": bool(pair)}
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
