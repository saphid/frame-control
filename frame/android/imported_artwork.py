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
        self.guard = f"""
          const id = {self.appid};
          const sid = (typeof App !== 'undefined' && App?.m_strSteamID)
            || (typeof g_steamID === 'string' && g_steamID)
            || (typeof loginStore !== 'undefined' && loginStore?.accountID);
          if (![String({self.account}), '{76561197960265728 + int(self.account)}'].includes(String(sid))
              || !appStore.allApps.some(a => a.appid === id && a.app_type === 1073741824))
            throw Error('Check the active Steam account and shortcut on the Frame.');
        """

    def icon(self, required=True):
        # Some clients expose the path live. icon_data on the overview is
        # image data, not the path needed by SetShortcutIcon.
        path = steam.evaluate("(() => {" + self.guard + """
          const d = typeof appDetailsStore !== 'undefined' && appDetailsStore.GetAppDetails(id);
          return typeof d?.strShortcutIcon === 'string' ? d.strShortcutIcon : null;
        })()""")
        if isinstance(path, str):
            return path
        rows = [s for s in _read_vdf_accounts(include_icon=True)[1].get(self.account, []) if s["appid"] == self.appid]
        if len(rows) == 1 and isinstance(rows[0]["icon"], str) and "\ufffd" not in rows[0]["icon"]:
            return rows[0]["icon"]
        if required:
            sys.exit("Steam hasn't saved the shortcut icon yet. Try again in a moment.")
        return ""

    def files(self, slot):
        stem = str(self.appid) + steam.GRID_FILES[steam.ASSETS[slot]]
        return {ext: safe(self.grid / (stem + "." + ext)) for ext in ("png", "jpg", "jpeg")}

    def current(self, slot):
        if slot == "icon":
            return self.icon()
        return {ext: base64.b64encode(read(path, steam.MAX_ART)).decode()
                for ext, path in self.files(slot).items() if path.exists()}

    def apply(self, slot, before, after):
        if slot == "icon":
            steam.evaluate("(() => {" + self.guard + "SteamClient.Apps.SetShortcutIcon(id, "
                           + json.dumps(after) + ");})()")
            for _ in range(20):
                if self.icon() == after:
                    return
                time.sleep(.15)
            sys.exit("Steam hasn't saved the new icon. Check the shortcut and try again.")
        kind = steam.ASSETS[slot]
        files = self.files(slot)
        # Set first. A rejected upload must never clear the old image.
        if after:
            for ext, data in after.items():
                path = files[ext]
                steam.evaluate("(async () => {" + self.guard +
                               f"await SteamClient.Apps.SetCustomArtworkForApp(id, {json.dumps(data)}, "
                               f"{json.dumps(ext)}, {kind});" + "})()", timeout=60)
                if not path.exists() or read(path, steam.MAX_ART) != base64.b64decode(data, validate=True):
                    sys.exit("Steam hasn't saved the artwork. Check it on the Frame and try again.")
            # Steam leaves PNG and JPEG variants side by side. Only retire
            # variants we just saved, never a new file put there by Steam.
            for ext in before.keys() - after.keys():
                path = files[ext]
                if path.exists() and read(path, steam.MAX_ART) == base64.b64decode(before[ext]):
                    path.unlink()
        else:
            steam.evaluate("(async () => {" + self.guard +
                           f"await SteamClient.Apps.ClearCustomArtworkForApp(id, {kind});" + "})()")
            if self.current(slot):
                sys.exit("Steam couldn't clear the artwork. Try again.")

    def fingerprint(self, slot, value):
        if slot != "icon":
            return {ext: digest(data.encode()) for ext, data in value.items()}
        # An icon can change in place without a new shortcut path.
        path = Path(value)
        if path.parent == self.root and path.is_file():
            return [value, digest(read(path, steam.MAX_ART))]
        return [value]

    def change(self, slot, image=None):
        original = self.root / (slot + ".original")
        record = self.root / (slot + ".json")
        if record.exists() and not original.exists():
            sys.exit("The original artwork is missing. Check the saved artwork on the Frame.")
        if not image and not original.exists():
            return
        saved = json.loads(read(record, 2048)) if record.exists() else []
        before = self.current(slot)
        live = self.fingerprint(slot, before)
        if image:
            after = image
            if slot == "icon":
                raw = base64.b64decode(image["png"])
                path = self.root / (digest(raw) + ".png")
                after = str(path)
            if saved and live not in saved:
                sys.exit("The artwork changed in Steam. Reset to Auto to keep that change, then try again.")
            if not original.exists():
                write(original, json.dumps(before).encode())
            if slot == "icon":
                if path.exists() and read(path, steam.MAX_ART) != raw:
                    sys.exit("The icon file changed on the Frame. Choose a different image.")
                write(path, raw)
            # Record both sides of a pending replacement before calling Steam.
            # A lost connection on either side can still be reset.
            applied = self.fingerprint(slot, after)
            pending = [live, applied]
            if slot != "icon":
                pending.append({**live, **applied})  # Steam wrote the new format, old one still present
            write(record, json.dumps(pending).encode())
            self.apply(slot, before, after)
            write(record, json.dumps([applied]).encode())
        else:
            if live in saved:
                after = json.loads(read(original, 5 * steam.MAX_ART))
                if after != before:
                    self.apply(slot, before, after)
            elif slot != "icon" and len(saved) == 1:
                # A new Steam choice in another format can coexist with our
                # copy. Retire only the exact file we wrote.
                for ext, path in self.files(slot).items():
                    if ext in live and live[ext] == saved[0].get(ext):
                        if read(path, steam.MAX_ART) == base64.b64decode(before[ext]):
                            path.unlink()
            record.unlink(missing_ok=True)
            original.unlink()
        if slot == "icon":
            # Only remove files from our own recorded uploads. An in-place
            # edit or a different path chosen in Steam belongs to the user.
            keep = after if image or live in saved else before
            for entry in saved:
                if len(entry) == 2 and entry[0] != keep:
                    path = Path(entry[0])
                    if (path.parent == self.root and path.name == entry[1] + ".png" and path.is_file()
                            and digest(read(path, steam.MAX_ART)) == entry[1]):
                        path.unlink()

    def preview(self, slot):
        if slot == "icon":
            path = Path(self.icon(required=False).strip('"'))
            if not path.is_absolute() or not _inside_home(str(path)) or not path.is_file() or path.resolve() != path:
                return None
            ext = path.suffix.lower().lstrip(".")
            if ext not in ("png", "jpg", "jpeg", "gif") or path.stat().st_size > steam.MAX_ART:
                return None
        else:
            for ext, path in self.files(slot).items():
                if path.is_file():
                    break
            else:
                return None
        return ext, path

    def run(self, job):
        action, slot = job["action"], job["slot"]
        if action == "image":
            if slot != "icon":
                steam.evaluate("(() => {" + self.guard + "})()")
            pair = self.preview(slot)
            return base64.b64encode(read(pair[1], steam.MAX_ART)).decode() if pair else None
        if action == "set":
            image = render(slot, job["image"])
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.change(slot, image)
        if action == "reset" and self.root.exists():
            for key in ([slot] if slot else steam.ASSETS):
                self.change(key)
            if not any(self.root.iterdir()):
                self.root.rmdir()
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
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("Couldn't read or save the artwork. Check the files and free space on the Frame.")
    finally:
        os.close(lock)
