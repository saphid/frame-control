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
import frame_titles
from frame_android import FrameError
from frame_existing import ConflictError, NotFoundError

TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
STEAM_APPS = ".local/share/Steam/steamapps"
MAX_NAMES = 12  # names of a folder's contents shown before deleting it
FIRST_SHORTCUT_ID = 1 << 31  # shortcut and Lepton instance IDs start here; real Steam apps sit far below


# ---- Which files belong to the app ------------------------------------------

def _inside(path, folder):
    return bool(path and folder) and path.startswith(folder.rstrip("/") + "/")


def _own_folder(folder, home):
    """True for a folder an app can have to itself, unlike ~/Games, ~/Downloads or ~/.local/bin."""
    if not _inside(folder, home):
        return False
    parts = posixpath.relpath(folder, home).split("/")
    return (len(parts) >= 2 and not any(p.startswith(".") for p in parts)
            and parts not in (["Applications", "Android"],))


def _split(text):
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _names_something(args):
    """True when a program is told what to open, not only how to run."""
    return any("/" in a or "\\" in a or not (a.startswith("-") or a.isdigit()) for a in args)


def _opens_something_else(shortcut, check, *, flatpak_id=None):
    """True when the shortcut hands its program something to open.

    A game started through Heroic, RetroArch or a browser is such a shortcut: the program it runs
    isn't the game, so deleting that program would take away far more than the user asked for.
    """
    exe = frame_existing._normalize_shortcut_exe(shortcut.get("exe"))
    args = []
    if exe != check.get("token") and exe.strip() != check.get("token"):
        words = _split(exe)
        while words and "=" in words[0] and not words[0].startswith(("/", ".", "~")):
            words.pop(0)
        args += words[1:]
    options = _split(shortcut.get("launch_options") or "")
    if "%command%" in options:
        options = options[options.index("%command%") + 1:]
    args += options
    if flatpak_id:
        if flatpak_id not in args:
            return True
        args = args[args.index(flatpak_id) + 1:]
    return _names_something(args)


class _Frame:
    """One probe of the Frame, with the lookups a deletion needs."""

    def __init__(self, probe):
        self.probe = probe
        self.home = probe.get("home") or ""
        self.aliases = tuple(a for a in probe.get("home_aliases") or [] if isinstance(a, str) and a)
        account, state, _, _ = frame_existing._determine_steam_account(probe)
        active, other, _, _ = frame_existing._collect_live_shortcuts(probe, account, state)
        self.active, self.shortcuts = active, active + other
        self.steam_ready = bool((probe.get("cef") or {}).get("running")) and state == "active"

    def rows(self, key):
        return [r for r in self.probe.get(key) or [] if isinstance(r, dict)]

    def check(self, shortcut):
        return frame_existing._shortcut_check_lookup(self.probe.get("shortcut_checks"), shortcut)

    def exe(self, shortcut):
        return frame_existing._shortcut_resolved_exe_path(
            shortcut, self.check(shortcut), home=self.home, home_aliases=self.aliases)

    def start_dir(self, shortcut):
        return self.check(shortcut).get("resolved_start_dir") or frame_existing._normalize_probe_path(
            frame_existing._normalize_shortcut_start_dir(shortcut.get("start_dir")),
            home=self.home, home_aliases=self.aliases)

    def show(self, path):
        return "~/" + posixpath.relpath(path, self.home) if _inside(path, self.home) else path

    def refuse_if_shared(self, path, own, exe=""):
        """Refuse to delete a path that something other than this app also needs."""
        def uses(other):
            return other == path or _inside(other, path)

        for sc in self.shortcuts:
            if sc is own:
                continue
            options = sc.get("launch_options") or ""
            if (uses(self.exe(sc)) or uses(self.start_dir(sc))
                    or path in options or self.show(path) in options):
                raise ConflictError(f"{sc['name']} in Steam also uses {self.show(path)}, "
                                    "so Frame Control won't delete it.")
        for entry in self.rows("desktop_entries"):
            if entry.get("resolved_exe") != exe and (uses(entry.get("resolved_exe")) or path in (entry.get("exec") or "")):
                raise ConflictError(f"{entry.get('name')} also uses {self.show(path)}, "
                                    "so Frame Control won't delete it.")
        installed = self.rows("managed_android") + [d for d in self.rows("devkit") if d.get("frame_control")]
        for app in installed:
            if uses(app.get("path")) or _inside(path, app.get("path")):
                raise ConflictError(f"{self.show(path)} belongs to an app Frame Control installed. "
                                    "Remove that app instead.")


def _program_target(frame, exe, start_dir, own):
    """The files to delete for an app that is known only by the program it starts."""
    if not _inside(exe, frame.home):
        raise ConflictError("It starts a program outside the home folder, such as a system app or one on a "
                            "memory card. Frame Control only deletes apps in the home folder.")
    if exe.lower().endswith(".appimage"):
        frame.refuse_if_shared(exe, own, exe)  # an AppImage is the whole app in one file
        return {"path": exe, "type": "file"}
    folder = posixpath.dirname(exe)
    # Start In is the game's own folder when the program sits deeper in it, such as bin/game.
    if _inside(folder, start_dir) and _own_folder(start_dir, frame.home):
        folder = start_dir
    if not _own_folder(folder, frame.home):
        raise ConflictError(f"Its files are in {frame.show(folder)}, which can hold other things too. "
                            "Frame Control can't tell which files belong to this app, so delete them on the Frame.")
    frame.refuse_if_shared(folder, own, exe)
    return {"path": folder, "type": "dir"}


def _data_paths(frame, own, instance):
    """Where Steam and Lepton keep this app's saves, unless another app shares the same ID."""
    taken = {sc["appid"] for sc in frame.shortcuts if sc is not own}
    for app in frame.rows("managed_android"):
        taken |= {app.get("instance"), app.get("shortcut")}
    hints = [frame.check(sc).get("script_hint") or {} for sc in frame.shortcuts]
    homes = {(u.get("path"), u.get("instance")) for u in frame.rows("unmanaged_android")}
    homes |= {(h.get("parent"), h.get("instance")) for h in hints}
    if sum(i == instance for _, i in homes) > 1:  # two apps, one environment
        taken.add(instance)
    ids = {i for i in (own and own["appid"], instance) if i and FIRST_SHORTCUT_ID <= i < 1 << 32 and i not in taken}
    return [f"{frame.home}/{STEAM_APPS}/{kind}/{i}" for i in sorted(ids) for kind in ("compatdata", "shadercache")]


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

    own = None
    if launcher.get("method") == "steam_shortcut":
        own = next((sc for sc in frame.active if sc["appid"] == launcher.get("appid")), None)
    elif launcher.get("method") == "devkit":
        devkit = next((d for d in frame.rows("devkit") if d.get("id") == launcher.get("devkit_id")), {})
        own = next((sc for sc in frame.active if frame_existing._shortcut_matches_devkit(
            sc, frame.check(sc), devkit, home=frame.home, home_aliases=frame.aliases)), None)
    if own and not frame.steam_ready:
        raise ConflictError("Start Steam on the Frame and sign in first, so its Steam shortcut can go too.")

    found = {"files": [], "data": [], "data_always": False, "flatpak": None, "devkit": None,
             "shortcut": {"appid": own["appid"], "name": own["name"]} if own else None}

    if kind == "devkit":
        devkit = next((d for d in frame.rows("devkit") if d.get("id") == item.get("devkit_id")), None)
        if not devkit or devkit.get("is_symlink") or devkit.get("reserved"):
            raise ConflictError(f"Frame Control can't confirm {name} on this Frame.")
        frame.refuse_if_shared(devkit["path"], own)
        # Steam's own devkit tool deletes the title together with its Proton saves.
        found.update(devkit=devkit["id"], data_always=True, files=[{"path": devkit["path"], "type": "dir"}])
        return found

    if own and _opens_something_else(own, frame.check(own), flatpak_id=item.get("flatpak_id")):
        program = item.get("flatpak_id") or posixpath.basename(frame.exe(own))
        raise ConflictError(f"Its Steam shortcut opens something through {program}, "
                            "so deleting that program would remove more than this app.")

    if kind == "flatpak":
        app = item.get("flatpak_id")
        if not any(f.get("id") == app and f.get("installation") == "user" for f in frame.rows("flatpaks")):
            raise ConflictError("It's a system app, which Frame Control doesn't delete.")
        for sc in frame.shortcuts:
            if sc is not own and app == frame_existing._extract_flatpak_id_from_shortcut(
                    sc["exe"], sc["launch_options"], check=frame.check(sc)):
                raise ConflictError(f"{sc['name']} in Steam also uses this app, so Frame Control won't delete it.")
        found.update(flatpak=app, data=[f"{frame.home}/.var/app/{app}"])
        return found

    instance = None
    if kind == "android_unlinked":
        folder = next((u for u in frame.rows("unmanaged_android") if u.get("folder") == item.get("android_folder")), None)
        if not folder or folder.get("is_symlink"):
            raise ConflictError(f"Frame Control can't confirm {name} on this Frame.")
        frame.refuse_if_shared(folder["path"], None)
        found["files"] = [{"path": folder["path"], "type": "dir"}]
        instance = folder.get("instance")
    elif kind == "native_desktop":
        entry = next((d for d in frame.rows("desktop_entries") if d.get("file") == item.get("desktop_file")), None)
        if not entry or entry.get("is_symlink"):
            raise ConflictError(f"Frame Control can't confirm {name} on this Frame.")
        words = _split(entry.get("exec") or "")
        if words[:1] != [entry.get("exec_token")] or _names_something(
                [w for w in words[1:] if not re.fullmatch("%[a-zA-Z]", w)]):  # %U and such: files the user picks
            raise ConflictError("Its desktop entry opens something through another program, "
                                "so deleting that program would remove more than this app.")
        found["files"] = [_program_target(frame, entry.get("resolved_exe") or "", "", None),
                          {"path": f"{frame.home}/.local/share/applications/{entry['file']}", "type": "file"}]
    elif own:
        found["files"] = [_program_target(frame, frame.exe(own), frame.start_dir(own), own)]
        instance = (frame.check(own).get("script_hint") or {}).get("instance")
    else:
        raise ConflictError(f"Frame Control can't confirm which files belong to {name}.")
    found["data"] = _data_paths(frame, own, instance)
    return found


# ---- On the Frame -----------------------------------------------------------

REMOTE = r'''
import hashlib, json, os, shutil, stat, subprocess, sys

HOME = os.path.realpath(os.path.expanduser("~"))


def headset():
    try:
        with open("/etc/machine-id", encoding="utf-8", errors="replace") as f:
            mid = f.read(256).strip()
    except OSError:
        return None
    return hashlib.sha256(("frame-control-headset:" + mid).encode()).hexdigest()[:16] if mid else None


def look(want):
    """Facts about one file or folder, or why it must not be deleted. None if it isn't there."""
    path = want["path"]
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    out = {"path": path, "type": want["type"], "dev": st.st_dev, "ino": st.st_ino, "size": 0, "count": 0, "names": []}
    right_type = stat.S_ISDIR(st.st_mode) if want["type"] == "dir" else stat.S_ISREG(st.st_mode)
    if os.path.realpath(path) != path or not path.startswith(HOME + "/") or not right_type:
        out["problem"] = "it is a link to somewhere else"
        return out
    if not os.access(os.path.dirname(path), os.W_OK | os.X_OK):
        out["problem"] = "Frame Control isn't allowed to change it"
    if want["type"] == "file":
        out.update(size=st.st_size, count=1)
        return out
    try:
        out["names"] = sorted(os.listdir(path))
    except OSError:
        pass
    for base, dirs, files in os.walk(path):
        if not want.get("data") and not os.access(base, os.W_OK | os.X_OK):
            out["problem"] = "Frame Control isn't allowed to change everything in it"
        for name in dirs + files:
            try:
                one = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            if one.st_dev != st.st_dev:
                out["problem"] = "another drive is connected inside it"
                return out
            if not stat.S_ISDIR(one.st_mode):
                out["size"] += one.st_size
                out["count"] += 1
    return out


def users(paths):
    """The first running program that was started from, or works in, one of the paths."""
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        used = []
        for link in ("exe", "cwd"):
            try:
                used.append(os.readlink("/proc/%s/%s" % (pid, link)))
            except OSError:
                pass
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                used += f.read(65536).decode("utf-8", "replace").split("\0")
            with open("/proc/%s/comm" % pid, encoding="utf-8", errors="replace") as f:
                name = f.read().strip()
        except OSError:
            continue
        if any(u == p or u.startswith(p + "/") for u in used for p in paths):
            return name or "a program"
    return None


def flatpak_running(app):
    try:
        r = subprocess.run(["flatpak", "ps", "--columns=application"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return app in r.stdout.split()


def remove(item, data):
    path = item["path"]
    try:
        if item["type"] == "file":
            os.unlink(path)
        else:
            shutil.rmtree(path)
    except OSError as e:
        # Android's own files in a Lepton environment belong to its container's users.
        if not data:
            return str(e)
        try:
            r = subprocess.run(["podman", "unshare", "rm", "-rf", "--one-file-system", "--", path],
                               capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            return str(e)
        if r.returncode or os.path.lexists(path):
            return (r.stderr or str(e)).strip()[-300:]
    return None


def main():
    if headset() != JOB["headset_id"]:
        return {"error": "Another Frame is connected now."}
    seen = [look(w) for w in JOB["files"] + JOB["data"]]
    files, data = seen[:len(JOB["files"])], [d for d in seen[len(JOB["files"]):] if d]
    out = {"files": files, "data": data,
           "in_use": users([s["path"] for s in seen if s])
           or (JOB["flatpak"] if JOB["flatpak"] and flatpak_running(JOB["flatpak"]) else None)}
    if not JOB["delete"]:
        return out
    if out["in_use"]:
        return {"error": "The app was started again."}
    for want, now in zip(JOB["files"] + JOB["data"], seen):
        if not now or now.get("problem") or (now["dev"], now["ino"]) != (want["dev"], want["ino"]):
            return {"error": "The files on the Frame have changed."}
    failed = []
    for i, item in enumerate(seen):
        is_data = i >= len(files)
        error = remove(item, is_data)
        if error:
            failed.append({"path": item["path"], "data": is_data, "error": error})
            if not is_data:
                break
    return {"failed": failed}


print(json.dumps(main()))
'''


def _on_frame(headset_id, files, data, flatpak=None, delete=False):
    job = {"headset_id": headset_id, "files": files, "data": data, "flatpak": flatpak, "delete": delete}
    raw = frame_android.ssh("python3 -", input=f"import json\nJOB = json.loads({json.dumps(job)!r})\n{REMOTE}",
                            timeout=900 if delete else 180)
    try:
        out = json.loads(raw.strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = None
    if not isinstance(out, dict):
        raise FrameError("The Frame gave no clear answer about the app's files. Check it on the Frame.")
    if out.get("error"):
        raise ConflictError(f"{out['error']} No files were deleted. Look at it again before deleting.")
    return out


# ---- Preview and delete -----------------------------------------------------

def _plan(item_id, device_id):
    if not isinstance(item_id, str) or not frame_existing.IMPORT_ID_RE.fullmatch(item_id):
        raise FrameError("Invalid imported app ID.")
    probe = frame_existing.probe_frame()
    headset_id = frame_existing._valid_headset_id(probe.get("headset_id"))
    saved = frame_existing.saved_items_for(headset_id=headset_id, device_id=device_id)
    item = next((i for i in frame_existing.reconcile_items(saved, probe) if i["id"] == item_id), None)
    if not item:
        raise NotFoundError("That imported app is not registered for this Frame.")
    if not headset_id:
        raise ConflictError("Frame Control can't tell which Frame this is, so it won't delete anything.")
    frame = _Frame(probe)
    found = _find(item, frame)
    seen = _on_frame(headset_id, found["files"], [{"path": p, "type": "dir", "data": True} for p in found["data"]],
                     flatpak=found["flatpak"])
    if seen["in_use"]:
        raise ConflictError(f"{item['name']} is in use on the Frame ({seen['in_use']}). Close it first.")
    for want, now in zip(found["files"], seen["files"]):
        if not now:
            raise ConflictError(f"{frame.show(want['path'])} is no longer on the Frame.")
        if now.get("problem"):
            raise ConflictError(f"Frame Control won't delete {frame.show(want['path'])}: {now['problem']}.")
    found["files"] = seen["files"]
    found["data"] = [{**d, "data": True} for d in seen["data"] if not d.get("problem")]
    # What the user agrees to. Sizes stay out: a log that grew by a line doesn't make it another app.
    agreed = [headset_id, item_id, found["flatpak"], found["devkit"], found["shortcut"],
              [[f["path"], f["dev"], f["ino"], f["names"]] for f in found["files"]],
              [[d["path"], d["dev"], d["ino"]] for d in found["data"]]]
    found["token"] = hashlib.sha256(json.dumps(agreed, sort_keys=True).encode()).hexdigest()
    return item, frame, headset_id, found


def preview(item_id, device_id=None):
    """What deleting this imported app would remove. Changes nothing."""
    try:
        item, frame, _, found = _plan(item_id, device_id)
    except NotFoundError:
        raise
    except ConflictError as e:
        return {"id": item_id, "can_delete": False, "reason": str(e)}
    return {
        "id": item_id, "name": item["name"], "can_delete": True, "token": found["token"],
        "files": [{"path": frame.show(f["path"]), "folder": f["type"] == "dir", "size": f["size"], "count": f["count"],
                   "names": f["names"][:MAX_NAMES], "more": max(0, len(f["names"]) - MAX_NAMES)}
                  for f in found["files"]],
        "flatpak": found["flatpak"],
        "shortcut": found["shortcut"]["name"] if found["shortcut"] else None,
        "data": [{"path": frame.show(d["path"]), "size": d["size"]} for d in found["data"]],
        "data_always": found["data_always"],
    }


def delete(item_id, token, delete_data=False, device_id=None):
    """Delete an imported app that preview() described, and forget its reference."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise FrameError("Look at what will be deleted first.")
    if not frame_android._install_lock.acquire(blocking=False):  # an install may be writing to the same folders
        raise ConflictError("An install is running. Delete the app when it has finished.")
    try:
        item, frame, headset_id, found = _plan(item_id, device_id)
        if found["token"] != token:
            raise ConflictError("The app changed on the Frame since you looked. Nothing was deleted. "
                                "Look at it again before deleting.")
        name, warnings = item["name"], []
        data = found["data"] if delete_data else []
        if found["devkit"]:
            frame_titles.remove(found["devkit"])
        else:
            if found["flatpak"]:
                frame_android.ssh("flatpak uninstall --user -y --noninteractive -- " + shlex.quote(found["flatpak"]),
                                  timeout=300)
            if found["files"] or data:
                try:
                    failed = _on_frame(headset_id, found["files"], data, delete=True)["failed"]
                except FrameError as e:
                    if not found["flatpak"]:
                        raise
                    # The app itself is gone by now; only its saves are left to report.
                    failed = [{"path": d["path"], "data": True, "error": str(e)} for d in data]
                for failure in failed:
                    where = f"{frame.show(failure['path'])}: {failure['error']}"
                    if not failure["data"]:
                        raise FrameError(f"Could not delete all of {name}. Some files may be gone. Check {where}")
                    warnings.append(f"Its saves and app data could not all be deleted. Check {where}")
            if found["shortcut"]:
                try:
                    frame_android.shortcut_tool("remove", str(found["shortcut"]["appid"]))
                except FrameError:
                    warnings.append("Its Steam shortcut could not be removed. Remove it in Steam on the Frame.")
        try:
            frame_existing.forget(item_id, headset_id=headset_id, device_id=device_id)
        except NotFoundError:
            pass  # another window forgot it meanwhile
    finally:
        frame_android._install_lock.release()
    message = f"Deleted {name} from the Frame."
    if found["data"] and not delete_data:
        message += " Its saves and app data are still there."
    return {"message": " ".join([message, *warnings]), "removed": item, "warnings": warnings}
