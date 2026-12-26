"""The headsets Frame Control knows, and the addresses each can be reached at.

One headset can answer at several addresses: a LAN IP at home, another in the
office, its mDNS name (frame.local), its Tailscale IP or MagicDNS name. The
registry keeps them all, learns which worked on which network, and hands the
connector (frame_link.py) an order to try them in.

Stored as JSON in frame_host.data_dir("devices.json"). The format is plain so the
iPhone app can share it later; docs/devices.md describes it:

  {"version": 1, "active": "<device id>",
   "devices": [{"id", "name", "alias", "user", "port", "identity_files",
                "addresses": [{"host", "kind": lan|mdns|tailscale|manual, "label",
                               "networks": [network ids it worked on], "last_ok", "last_rtt_ms"}]}],
   "networks": {"<network id>": {"name", "ssid", "gateway", "gateway_mac", "last_seen"}}}

Headsets set up before this existed live only in ~/.ssh/config, in the managed
`# >>> steam-frame (ALIAS) >>>` blocks that scripts/connect.sh and
ui/frame_connect.py write; they're imported from there, so nobody has to add
them again. Each device keeps its alias: Terminal's `ssh frame` and the helper
scripts go on working, and the connector rewrites the block's HostName to the
last address that worked, so they follow it.

Host keys are pinned per headset, not per address: ssh gets
`-o HostKeyAlias=frame-control-<id>` and a known_hosts file of the headset's own
(~/.ssh/frame-control-hosts/<id>), so a different device answering at a
remembered IP is caught.

Python stdlib only.
"""
import base64
import contextlib
import copy
import errno
import hashlib
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import frame_host
import frame_network

VERSION = 1
PIN_RECOVERY = "Restore access to the saved headset keys and the list of headsets so Frame Control can recover them. Then try again."
# Everything here can end up in ssh arguments or ~/.ssh/config, so nothing that
# could start an option, add a line, or carry a directive.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
HOST_RE = re.compile(r"[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}(%[A-Za-z0-9._-]{1,32})?")
TEXT_MAX = 60
KINDS = ("lan", "mdns", "tailscale", "manual")
KIND_LABEL = {"lan": "Local network", "mdns": "mDNS (.local)", "tailscale": "Tailscale", "manual": "Other"}
DEFAULT_USER = "steamos"


class DeviceError(ValueError):
    """Bad input from the page; the server answers 400 with the message."""


def ssh_dir():
    """~/.ssh, or $FRAME_CONTROL_SSH_DIR in tests so they never touch the real one."""
    return Path(os.environ.get("FRAME_CONTROL_SSH_DIR") or Path.home() / ".ssh")


def ssh_config():
    return ssh_dir() / "config"


PIN_DIR = "frame-control-hosts"


def known_hosts(device_id):
    """The headset's own known_hosts file: one per headset, so saving or forgetting one
    headset's key (by ssh or by the app) can never touch another's."""
    return ssh_dir() / PIN_DIR / device_id


def known_hosts_opt(device_id):
    """How ssh is told about it. `~` rather than the full path when it's the usual
    place, so a home folder with a space in its name can't split the option."""
    if os.environ.get("FRAME_CONTROL_SSH_DIR"):
        return str(known_hosts(device_id))
    return f"~/.ssh/{PIN_DIR}/{device_id}"


def host_key_alias(device_id):
    return f"frame-control-{device_id}"


# ---- validation ----------------------------------------------------------------

def check_alias(alias):
    if not isinstance(alias, str) or not NAME_RE.fullmatch(alias):
        raise DeviceError("The SSH alias must be a plain name: letters, digits, dot, dash or underscore")
    return alias


def check_user(user):
    if not isinstance(user, str) or not NAME_RE.fullmatch(user):
        raise DeviceError("The user name must be letters, digits, dot, dash or underscore")
    return user


def check_host(host):
    host = host.strip() if isinstance(host, str) else host
    if (not isinstance(host, str) or not HOST_RE.fullmatch(host) or ".." in host
            or ("%" in host and ":" not in host.split("%")[0])):  # a zone only follows an IPv6 address
        raise DeviceError(f"{host!r} isn't a host name or IP address")
    return host


def check_port(port):
    if isinstance(port, bool):
        raise DeviceError("The port must be a number")
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise DeviceError("The port must be a number") from None
    if not 1 <= port <= 65535:
        raise DeviceError("The port must be between 1 and 65535")
    return port


def check_text(text, what):
    text = (text or "").strip() if isinstance(text, (str, type(None))) else None
    if text is None or len(text) > TEXT_MAX or re.search(r"[\x00-\x1f\x7f]", text):
        raise DeviceError(f"The {what} must be plain text of at most {TEXT_MAX} characters")
    return text


def check_kind(kind):
    if kind not in KINDS:
        raise DeviceError(f"The kind must be one of {', '.join(KINDS)}")
    return kind


def ssh_host(host):
    """A host for ssh's HostName, which expands %-tokens: an IPv6 zone's % is doubled."""
    return host.replace("%", "%%")


# ---- ~/.ssh/config's managed blocks ---------------------------------------------

BLOCK_RE = re.compile(r"# >>> steam-frame \((" + NAME_RE.pattern + r")\) >>>")


def begin_mark(alias):
    return f"# >>> steam-frame ({alias}) >>>"


def end_mark(alias):
    return f"# <<< steam-frame ({alias}) <<<"


def parse_blocks(text):
    """The managed blocks: [{"alias", "hostname", "user", "port", "identity_files"}]."""
    blocks, cur = [], None
    for line in config_lines(text):
        m = BLOCK_RE.fullmatch(line.strip())
        if m:
            cur = {"alias": m.group(1), "hostname": None, "user": None, "port": 22, "port_set": False,
                   "identity_files": []}
            continue
        if cur is None:
            continue
        if line.strip() == end_mark(cur["alias"]):
            blocks.append(cur)
            cur = None
            continue
        f = line.split(None, 1)
        if len(f) != 2:
            continue
        key, value = f[0].lower(), f[1].strip()
        if key == "hostname" and cur["hostname"] is None:
            cur["hostname"] = value.replace("%%", "%")
        elif key == "user" and cur["user"] is None:
            cur["user"] = value
        elif key == "port" and value.isdigit() and 1 <= int(value) <= 65535:
            cur["port"], cur["port_set"] = int(value), True
        elif key == "identityfile":
            cur["identity_files"].append(value)
    return blocks


def read_config(path=None, to_edit=False):
    """The text of ~/.ssh/config, "" without one. A byte that isn't UTF-8 and any line end are kept, for
    config_bytes() to give back. to_edit: raises OSError if there is one that can't be read, which isn't
    the same as having none."""
    path = Path(path or ssh_config())
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError as e:
        why = e.strerror or str(e)
        if isinstance(e, FileNotFoundError):
            if not os.path.lexists(path):
                return ""
            why = "it's a link to a file that isn't there"
        if to_edit:
            raise OSError(f"{path} can't be read, so nothing was changed in it ({why})") from e
        return ""


def config_bytes(text):
    return text.encode("utf-8", "surrogateescape")


class Line(str):
    """A line of the config without its line end. `raw` still has that."""


def config_lines(text):
    """The lines, split only where ssh does. An edit puts them back with config_text()."""
    lines = []
    for raw in re.findall(r"[^\n]*\n|[^\n]+", text):
        lines.append(Line(raw.removesuffix("\n").removesuffix("\r")))
        lines[-1].raw = raw
    return lines


def config_text(lines, before):
    """The text for these lines: the ones from config_lines(before) exactly as they were there, and new ones with the
    line end that its first has. A last line without one gets one only if another line follows it now."""
    end = "\r\n" if before.partition("\n")[0].endswith("\r") and "\n" in before else "\n"
    raws = [getattr(line, "raw", line + end) for line in lines]
    return "".join(raw if raw.endswith("\n") else raw + end for raw in raws[:-1]) + "".join(raws[-1:])


class BrokenBlock(OSError):
    """The marks of our block don't belong together, so what's between them could be the user's. Nothing is changed then."""


def find_block(lines, alias):
    """Where our block for alias is: (its first line, its last), or None. Everything that writes to the config goes by
    this. Raises BrokenBlock unless there's one beginning and one end, in that order, with only our lines between them."""
    begin, end = begin_mark(alias), end_mark(alias)
    marks = [(i, line == begin) for i, line in enumerate(lines) if line in (begin, end)]
    if not marks:
        return None
    if len(marks) > 2:
        problem = "duplicate managed block markers for"
    elif len({is_begin for _, is_begin in marks}) == 1:
        problem = "an incomplete managed block for"
    elif not marks[0][1]:
        problem = "malformed managed block markers for"
    elif not _only_ours(lines[marks[0][0] + 1:marks[1][0]], alias):
        problem = "something else inside the managed block for"
    else:
        return marks[0][0], marks[1][0]
    raise BrokenBlock(f"~/.ssh/config has {problem} '{alias}'; repair it before saving")


# A comment, or a word of letters and digits that isn't Host or Match, and then its value. ssh reads those two in many
# more spellings, with quotes inside the word too, so only what's plainly a setting counts as one.
PLAIN_SETTING = re.compile(r"[ \t]*(#|(?!(host|match)[ \t=])[a-z0-9]+[ \t=])", re.I | re.A)


def _only_ours(lines, alias):
    """Whether they're what every version has written: "Host ALIAS" first, with its settings, then "Host *" with nothing
    after it. The user may have added plain settings and comments. Anything else, somebody else has written."""
    lines = [line for line in lines if line.strip(" \t")]
    if lines[-1:] == ["Host *"]:
        lines.pop()
    return lines[:1] == [f"Host {alias}"] and all(PLAIN_SETTING.match(line) for line in lines[1:])


# One edit of ~/.ssh/config at a time: between this app's threads (_config_lock) and
# with Set Up Connection (frame_connect.py and scripts/connect.sh take the same lock
# file). _edit_config also notices any other program writing in between.
_config_lock = threading.Lock()
LOCK_NAME = "config.frame-control.lock"


@contextlib.contextmanager
def file_lock(path, timeout=30):
    """An exclusive lock on `path` (created if need be) shared with other processes:
    POSIX record locks (what zsh's `zsystem flock` takes), or msvcrt on Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if frame_host.WINDOWS:
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise OSError(f"{path} stayed locked (is Set Up Connection running?)")
                time.sleep(0.1)
        yield
    finally:
        try:
            if frame_host.WINDOWS:
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.lockf(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def _write_config(path, text, expected):
    """Swap the file in whole (as frame_connect.write_config does), keeping it private.
    Returns False, writing nothing, if the file no longer holds `expected`."""
    fd_, tmp = tempfile.mkstemp(prefix="config.frame-control.", dir=str(path.parent))
    tmp = Path(tmp)
    try:
        with os.fdopen(fd_, "wb") as fh:
            fh.write(config_bytes(text))
        frame_host.make_private(tmp)  # best effort: an edit still beats none (repair_permissions insists)
        for attempt in range(20):  # Windows: a running ssh.exe can hold the file for a moment
            if read_config(path, to_edit=True) != expected:
                return False
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:
                time.sleep(0.25)
        raise OSError(f"{path} stayed locked by another program")
    finally:
        if tmp.exists():
            tmp.unlink()


def _edit_config(path, change):
    """Apply change(lines) -> new lines or None to the file, retrying if another program
    wrote it meanwhile. -> True if the file changed."""
    with _config_lock, file_lock(path.with_name(LOCK_NAME)):
        for _ in range(5):
            text = read_config(path, to_edit=True)
            new = change(config_lines(text))
            if new is None:
                return False
            if _write_config(path, config_text(new, text), text):
                return True
        raise OSError(f"{path} kept changing while Frame Control tried to update it")


def let_ssh_read(path=None):
    """ssh refuses a config that others can write to. Take away that right, and change nothing else: a file that ssh
    accepts stays as it is, a read-only one too."""
    path = Path(path or ssh_config())
    try:
        if frame_host.WINDOWS:
            if path != Path.home() / ".ssh" / "config" or not path.exists():
                return  # ssh only checks its own default config, and only without -F
            r = frame_host.run_ssh(["ssh", "-G", "localhost"], capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", stdin=subprocess.DEVNULL, timeout=10)
            if r.returncode and frame_host.BAD_PERMISSIONS in (r.stderr or ""):
                repair_permissions(path)
        elif path.stat().st_mode & 0o022:
            path.chmod(path.stat().st_mode & 0o7755)
    except (OSError, subprocess.TimeoutExpired):
        pass


def repair_permissions(path=None):
    """Give ~/.ssh/config make_private's ACL by swapping in a byte-for-byte copy: for a
    file Windows' OpenSSH refuses ("Bad owner or permissions"). -> True only if the copy
    got that ACL and replaced the file."""
    path = Path(path or ssh_config())
    with _config_lock, file_lock(path.with_name(LOCK_NAME)):
        try:
            data = path.read_bytes()
        except OSError:
            return False
        fd_, tmp = tempfile.mkstemp(prefix="config.frame-control.", dir=str(path.parent))
        tmp = Path(tmp)
        try:
            with os.fdopen(fd_, "wb") as fh:
                fh.write(data)
            if not frame_host.make_private(tmp):
                return False
            for attempt in range(20):  # a running ssh.exe can hold the file for a moment
                try:
                    if path.read_bytes() != data:
                        return False
                    os.replace(tmp, path)
                    return True
                except PermissionError:
                    time.sleep(0.25)
            return False
        finally:
            if tmp.exists():
                tmp.unlink()


def rewrite_block(alias, path=None, hostname=None, user=None, port=None, expect=None):
    """Change HostName, User or Port inside ALIAS's managed block, leaving the rest of the
    file alone. -> True if the file changed. Does nothing if there's no such block, or
    if `expect` ({"hostname", "user", "port"}; None values match anything) no longer
    describes the block, checked under the lock: someone else changed it meanwhile."""
    def change(lines):
        at = find_block(lines, alias)
        if not at:
            return None
        block = next((b for b in parse_blocks("\n".join(lines[at[0]:at[1] + 1])) if b["alias"] == alias), None)
        # A port the block doesn't set is inherited from elsewhere in the file: not compared.
        if expect and (not block or any(v is not None and block[k] != v and (k != "port" or block["port_set"])
                                        for k, v in expect.items())):
            return None
        # Port 22 needs no line, unless the block would otherwise inherit another port
        # from a later Host entry (which ssh would use).
        force = bool(port) and block is not None and not block["port_set"] and \
            effective_port(alias, config_path) != int(port)
        return _rewritten(lines, at, hostname, user, port, force)
    config_path = Path(path or ssh_config())
    return _edit_config(config_path, change)


def _rewritten(lines, at, hostname, user, port, force_port=False):
    i, j = at
    block = lines[i:j]
    want = {"hostname": ssh_host(hostname) if hostname else None, "user": user,
            "port": str(port) if port else None}
    out, seen = [], set()
    for line in block:
        f = line.split(None, 1)
        key = f[0].lower() if f else ""
        if key in want and want[key] is not None and key not in seen:
            seen.add(key)
            # An existing Port line is kept, even for 22: dropping it could let a later
            # `Host *` Port apply to Terminal but not to the app.
            out.append(f"  {f[0]} {want[key]}")
        else:
            out.append(line)
    if want["port"] and (want["port"] != "22" or force_port) and "port" not in seen:
        at = next((n + 1 for n, line in enumerate(out) if line.split(None, 1)[:1] == ["HostName"]), 2)
        out.insert(at, f"  Port {want['port']}")
    new = lines[:i] + out + lines[j:]
    return None if new == lines else new


def remove_block(alias, path=None):
    def change(lines):
        at = find_block(lines, alias)
        return lines[:at[0]] + lines[at[1] + 1:] if at else None
    return _edit_config(Path(path or ssh_config()), change)


def reads_by_itself(config):
    """Whether it's the config file that ssh takes without -F: the one in the account's home folder, whatever $HOME says."""
    if frame_host.WINDOWS:
        home = Path.home()
    else:
        import pwd
        try:
            home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        except KeyError:
            home = None
    return bool(home) and Path(config) == home / ".ssh" / "config"


def ask_ssh(config, *args):
    """What ssh answers with this config file. With -F it leaves out the computer's own, /etc/ssh/ssh_config, so that's only
    for a file it wouldn't read by itself, or one it refuses, say because others can write to it."""
    for option in ([], ["-F", str(config)]) if reads_by_itself(config) else (["-F", str(config)],):
        r = frame_host.run_ssh(["ssh", *option, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               stdin=subprocess.DEVNULL, timeout=10)
        if r.returncode == 0:
            break
    return r


def effective_port(alias, config):
    """The port ssh uses for ALIAS with this config file, else 22."""
    try:
        out = ask_ssh(config, "-G", alias).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 22
    m = re.search(r"^port (\d+)$", out, re.M)
    port = int(m.group(1)) if m else 22
    return port if 1 <= port <= 65535 else 22


# ---- pinned host keys -------------------------------------------------------------

def _keygen(*args):
    try:
        return frame_host.run_ssh(["ssh-keygen", *args], capture_output=True, stdin=subprocess.DEVNULL, text=True,
                                  encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _saved_pin(device_id):
    """The text of the headset's known_hosts file, "" without one. Raises OSError if it can't be read, which isn't the
    same: it may hold a key."""
    path = known_hosts(device_id)
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return ""


def pinned(device_id):
    """Whether a key is saved for the headset. Entries are plain text (ssh gets
    HashKnownHosts=no), but ask ssh-keygen too in case one was hashed."""
    target = known_hosts(device_id)
    try:
        lines = _saved_pin(device_id).splitlines()
    except OSError:
        return False
    name = host_key_alias(device_id)
    if any(line.split(None, 1)[0].split(",").count(name) for line in lines
           if line.strip() and not line.startswith("#")):
        return True
    r = _keygen("-F", name, "-f", str(target))
    return bool(r and r.returncode == 0 and r.stdout.strip())


def as_ssh_writes(host):
    """An IPv6 address has several spellings, and capitals don't matter in a name."""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host.lower()


def seed_pin(device_id, hosts, port=22, sources=None, known=None, *, seeded=None, journal=None):
    """Copy the host keys ssh already trusts for one of `hosts` into the headset's file
    under its alias, so moving to per-headset pinning asks nobody to trust anything again.
    -> True if a key is pinned. Never replaces what's in the file already, also if it can't be used.
    known: the fingerprints recorded for this headset, if it has any. Another key isn't its own."""
    try:
        if _saved_pin(device_id).strip():
            return pinned(device_id)
    except OSError:
        return False
    sources = sources or [ssh_dir() / "known_hosts", ssh_dir() / "known_hosts2"]
    name = host_key_alias(device_id)
    for host in hosts:
        host = as_ssh_writes(host)
        wanted = host if port == 22 else f"[{host}]:{port}"
        keys = []
        for src in sources:
            if not Path(src).is_file():
                continue
            r = _keygen("-F", wanted, "-f", str(src))
            for line in (r.stdout if r else "").splitlines():
                f = line.split()
                if len(f) >= 3 and not line.startswith("#") and not f[0].startswith("@") and (known is None or fingerprint(f[2]) in known):
                    keys.append(f"{name} {f[1]} {f[2]}")
        if keys:
            # A key may have been saved during the lookup. Only create a new
            # file at an absent path, and remember exactly what we installed.
            target = known_hosts(device_id)
            with _prepared_pin(keys) as tmp:
                if journal:
                    journal(target, _pin_stamp(Path(tmp))[:-1])
                try:
                    candidate = _install_new_pin(Path(tmp), target)
                except FileExistsError:
                    return pinned(device_id)
                if seeded is not None:
                    seeded.append((target, candidate))
                if journal:
                    journal(target, candidate)
            return True
    return False


def pin_dir():
    """Where the per-headset files go, created private: ssh won't create it itself."""
    d = ssh_dir() / PIN_DIR
    d.mkdir(**({} if frame_host.WINDOWS else {"mode": 0o700}), parents=True, exist_ok=True)
    return d


@contextlib.contextmanager
def _prepared_pin(lines, *, replacing=False):
    fd_, tmp = tempfile.mkstemp(prefix=".seed-", dir=str(pin_dir()))
    try:
        with os.fdopen(fd_, "wb") as fh:
            fh.write(lines if isinstance(lines, bytes) else ("\n".join(dict.fromkeys(lines)) + "\n").encode("utf-8"))
        frame_host.make_private(tmp)  # Windows: this user only, not the folder's inherited ACL
        yield tmp
    finally:
        with contextlib.suppress(OSError):
            # The moving journal needs both the stage and the original to
            # distinguish a failed move from a subsequent user deletion.
            if not replacing or _pin_stamp(Path(tmp + '.old')) is None:
                os.unlink(tmp)


def _write_pin(device_id, lines):
    target = known_hosts(device_id)
    with _prepared_pin(lines) as tmp:
        os.replace(tmp, target)


# The host key types OpenSSH writes to known_hosts.
KEY_TYPE_RE = re.compile(r"ssh-ed25519|ssh-rsa|ssh-dss|ecdsa-sha2-nistp(?:256|384|521)|"
                         r"sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com")


def fingerprint(blob):
    """OpenSSH's SHA256 fingerprint of a base64 key blob (what `ssh-keygen -l` and ssh -v print),
    or None if it isn't base64."""
    try:
        raw = base64.b64decode(blob, validate=True)
    except (ValueError, TypeError):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def key_entry(line, name):
    """(type, blob, fingerprint) from a known_hosts line for `name`, or None."""
    if not isinstance(line, str) or not isinstance(name, str):
        return None
    f = line.split()
    if len(f) < 3 or line.startswith("#") or name not in f[0].split(",") or not KEY_TYPE_RE.fullmatch(f[1]):
        return None
    fp = fingerprint(f[2])
    return (f[1], f[2], fp) if fp else None


def pinned_entries(device_id):
    """[(type, blob, fingerprint)] of the keys saved for a headset (plain entries only)."""
    try:
        lines = _saved_pin(device_id).splitlines()
    except OSError:
        return []
    name = host_key_alias(device_id)
    return [e for e in (key_entry(line, name) for line in lines) if e]


def pinned_keys(device_id):
    """[(type, fingerprint)] of the keys saved for a headset."""
    return [(kind, fp) for kind, _, fp in pinned_entries(device_id)]


def _pin_line(device_id, key_type, blob):
    if (not isinstance(key_type, str) or not KEY_TYPE_RE.fullmatch(key_type)
            or not isinstance(blob, str) or not fingerprint(blob)):
        raise DeviceError("That isn't an SSH host key")
    return f"{host_key_alias(device_id)} {key_type} {blob}"


def pin_key(device_id, key_type, blob):
    _write_pin(device_id, [_pin_line(device_id, key_type, blob)])


def _pin_stamp(path):
    # No open during rollback, even when the save ran out of file descriptors.
    # Include ctime *after* publication to detect in-place edits and chmod too.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return _stamp_of(info)


def _stamp_of(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _pin_state(path):
    stamp = _pin_stamp(path)
    # Linking or moving the original changes its ctime.
    return (stamp[:-1], path.read_bytes()) if stamp else None


def _link_pin(source, target):
    try:
        os.link(source, target, follow_symlinks=False)
        return True
    except (NotImplementedError, OSError) as exc:
        unsupported = (errno.EPERM, errno.ENOSYS, errno.EXDEV, getattr(errno, "ENOTSUP", -1),
                       getattr(errno, "EOPNOTSUPP", -1))
        if (isinstance(exc, OSError) and exc.errno not in unsupported
                and getattr(exc, "winerror", None) not in (1, 50)):
            raise
        return False


def _rename_new_pin(tmp, target):
    """Publish a complete file without replacing a concurrent save on a volume without hard links."""
    if frame_host.WINDOWS:
        os.rename(tmp, target)  # Windows never replaces an existing name
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    source, dest = os.fsencode(tmp), os.fsencode(target)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        at_fdcwd, no_replace = -100, 1
        result = libc.renameat2(at_fdcwd, source, at_fdcwd, dest, no_replace)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename_excl = 4
        result = libc.renamex_np(source, dest, rename_excl)
    else:
        raise OSError(errno.ENOTSUP, "Can't install the saved key atomically on this volume")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def _install_new_pin(tmp, target):
    """Never open the live key for writing, even on volumes without hard links."""
    candidate = _pin_stamp(tmp)
    if frame_host.WINDOWS:  # rename on Windows never replaces an existing name
        os.rename(tmp, target)
    elif _link_pin(tmp, target):
        tmp.unlink()
    else:
        _rename_new_pin(tmp, target)
    return _published_pin(target, candidate)


def _published_pin(target, candidate):
    installed = _pin_stamp(target)
    if not installed or installed[:-1] != candidate[:-1]:
        raise DeviceError("The saved SSH key changed. Check its key again.")
    return installed


@contextlib.contextmanager
def replacing_pin(device_id, keys, *, journal=None):
    """Install the confirmed key while saving Devices. Keep the original inode for rollback."""
    path = known_hosts(device_id)
    try:
        before = _pin_state(path)
    except OSError as exc:
        raise DeviceError("The saved SSH key can't be read, so it was left unchanged. "
                          "Restore read access to the key file, then check its key again.") from exc
    lines = [_pin_line(device_id, kind, blob) for kind, blob in keys]
    if not lines:
        raise DeviceError("No SSH host key to save")
    with _prepared_pin(lines, replacing=True) as tmp:
        original = Path(tmp + ".old")
        if journal:
            journal(path, _pin_stamp(Path(tmp))[:-1], original if before else None, before[0] if before else None)
        moved = False
        if before is not None and not _link_pin(path, original):
            # Move the original, including a relative symlink, within its directory.
            if journal:
                journal(path, _pin_stamp(Path(tmp))[:-1], original, before[0], "moving")
            os.rename(path, original)
            moved = True
        installed = None
        try:
            if (not moved and _pin_state(path) != before) or (before is not None and _pin_state(original) != before):
                raise DeviceError("The saved SSH key changed. Check its key again.")
            if moved or before is None:
                try:
                    installed = _install_new_pin(Path(tmp), path)
                except FileExistsError:
                    raise DeviceError("The saved SSH key changed. Check its key again.") from None
            else:
                candidate = _pin_stamp(Path(tmp))
                os.replace(tmp, path)
                installed = _published_pin(path, candidate)
            if journal:
                journal(path, installed, original if before else None, _pin_stamp(original) if before else None)
            yield path, installed, original if before is not None else None
        except BaseException:
            if (installed is not None or moved) and _pin_stamp(path) == installed:
                if before is None:
                    path.unlink()
                else:
                    try:
                        os.replace(original, path)
                    except OSError:
                        # Keep the moving stage if publication itself failed. If
                        # the replacement was installed, move it back to its
                        # unique stage. Intent alone never proves removal.
                        if journal and installed is not None and _pin_stamp(path) == installed:
                            journal(path, installed, original, _pin_stamp(original), "moving")
                            if _pin_stamp(path) == installed:
                                _rename_new_pin(path, Path(tmp))
                        raise
            if not moved and before is not None and (installed or _pin_state(path) == before):
                original.unlink(missing_ok=True)
            raise
        else:
            if before is not None:
                with contextlib.suppress(OSError):
                    original.unlink()


def scan_file(device_id):
    """(path, how ssh is told) for a throwaway known_hosts file that a key check writes the
    headset's key to, without touching the saved one. `~` as in known_hosts_opt."""
    name = f".scan-{device_id}-{secrets.token_hex(4)}"
    path = pin_dir() / name
    path.touch(**({} if frame_host.WINDOWS else {"mode": 0o600}))
    frame_host.make_private(path)
    return path, (str(path) if os.environ.get("FRAME_CONTROL_SSH_DIR") else f"~/.ssh/{PIN_DIR}/{name}")


def identity_established(device):
    """Whether this headset ever had an SSH identity here: the device's own flag (set once it
    had a key or a connection that worked, and never cleared, whatever happens to its
    addresses), a fingerprint recorded in devices.json, a pin file at all (even empty,
    unreadable or not parseable), or an address that worked. Then a missing or unusable pin
    fails closed, needing Check its key; only a headset with none of these may save the
    first key it meets (accept-new)."""
    if device.get("identity_established") or device.get("identity"):
        return True
    try:
        if os.path.lexists(known_hosts(device["id"])):
            return True
    except OSError:
        return True
    return any(a.get("last_ok") for a in device.get("addresses") or ())


def forget_pin(device_id):
    """Drop a headset's saved key (the headset was removed, or the API's forget-identity).
    The next connection trusts whatever key the headset shows, as a first connection does;
    the page's Trust a new key flow (frame_link) shows the key first instead."""
    try:
        known_hosts(device_id).unlink()
        return True
    except FileNotFoundError:
        return False


# ---- address order --------------------------------------------------------------------

def order_addresses(addresses, network_id, tailscale_up):
    """The order to try a device's addresses in, each with why it's there:
    known to work on this network, then mDNS, then Tailscale if it's up, then the rest
    (addresses that only ever worked elsewhere last). The user's order breaks ties."""
    def group(a):
        nets = a.get("networks") or []
        if network_id and network_id in nets:
            return 0, "worked on this network before"
        if a["kind"] == "mdns":
            return 1, "mDNS name"
        if a["kind"] == "tailscale":
            return (2, "Tailscale") if tailscale_up else (5, "Tailscale isn't running")
        if nets:
            return 4, "worked on another network"
        return 3, "not tried on this network yet"
    ranked = sorted(enumerate(addresses), key=lambda p: (group(p[1])[0], p[0]))
    return [(a, group(a)[1]) for _, a in ranked]


# ---- the registry ------------------------------------------------------------------------

def new_address(host, kind=None, label=""):
    host = check_host(host)
    return {"host": host, "kind": check_kind(kind) if kind else frame_network.guess_kind(host),
            "label": check_text(label, "label"), "networks": [], "last_ok": None, "last_rtt_ms": None}


class Registry:
    """devices.json, loaded once and saved on every change. Thread-safe."""

    # POSIX record locks exclude other processes, but two registries here can share one file.
    _writers = threading.RLock()

    def __init__(self, path=None, config=None):
        self.path = Path(path or frame_host.data_dir("devices.json"))
        self.config = Path(config) if config else None  # None: ssh_config() at call time
        self.lock = threading.RLock()
        self._depth = 0  # nested _changing() calls
        self._pending_recovery = None
        self._pin_journal = self.path.with_name(self.path.name + ".pins")
        self._stamp = None  # devices.json as last loaded or saved
        self._asked = True  # whether the user asked for the change that's being made
        self._unsaved = False  # that change couldn't be saved
        self.problem = None  # with devices.json, from load_saved()
        self._dropped = False  # some of what's in it isn't in self.data
        self._looked = 0  # when it was read last
        self.data = {"version": VERSION, "active": None, "devices": [], "networks": {}}
        self.blind = False  # it couldn't be read from the start: look() has to be called once it can be
        self.load()
        self.blind = bool(self._cant_change())
        self.pins_ready()

    # -- storage --
    def _file_stamp(self):
        return self._registry_stamp(self.path)

    @staticmethod
    def _registry_stamp(path):
        stat = path.stat()
        # Saves atomically replace the file. Fast consecutive saves can have the
        # same timestamp and size; its identity still changes in that case.
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size

    def look(self):
        """For whoever goes by the list, if it couldn't be read from the start: only this takes it in, so the headset in
        use doesn't change behind their back. -> whether it can be read now."""
        with self.lock:
            self.blind = False
            self.load()
            self.blind = bool(self._cant_change())
            return not self.blind

    def load(self):
        with self.lock:
            if self.blind:
                return
            stamp = None
            with contextlib.suppress(OSError):
                stamp = self._file_stamp()
            data, self.problem = frame_host.load_saved(self.path, lambda d: isinstance(d, dict) and isinstance(d.get("devices"), list))
            self._looked = time.monotonic()
            self._stamp = stamp if data or self.problem == frame_host.DAMAGED else None
            self._dropped = False
            if data:
                there = copy.deepcopy(data)
                if not isinstance(data.get("networks"), dict):
                    data["networks"] = {}
                else:
                    data["networks"] = {k: v for k, v in data["networks"].items()
                                        if isinstance(k, str) and isinstance(v, dict)}
                if "dismissed" in data and not isinstance(data.get("dismissed"), dict):
                    data["dismissed"] = {}
                data.setdefault("active", None)
                data["devices"] = [d for d in data["devices"] if self._sane(d)]
                self._dropped = frame_host.loses(there, data)
                # The headset in use is this server's own choice: another server picking a
                # different one mustn't move commands (an install, say) under it. The file's
                # choice is only where a server starts.
                # Kept even if another server removed it, so the connector can see that
                # (and not quietly move to another headset in the middle of an install).
                mine = self.data.get("active")
                if mine:
                    data["active"] = mine
                self.data = data

    @staticmethod
    def _sane(d):
        try:
            if not isinstance(d, dict):
                return False
            check_alias(d["alias"])
            raw_addrs = d.get("addresses")
            if not isinstance(raw_addrs, list):
                raw_addrs = []
            d["addresses"] = [a for a in raw_addrs if isinstance(a, dict)
                              and isinstance(a.get("host"), str) and HOST_RE.fullmatch(a["host"])
                              and ".." not in a["host"] and a.get("kind") in KINDS]
            for a in d["addresses"]:
                nets = a.get("networks")
                a["networks"] = [n for n in nets if isinstance(n, str)] if isinstance(nets, list) else []
                if not isinstance(a.get("label"), str):
                    a["label"] = ""
                # Old or hand-edited registries must not turn a cached route into an
                # arbitrary hostname or an SSH option. Only a numeric address is used.
                if not frame_network.valid_ip(a.get("last_ip", "")):
                    a.pop("last_ip", None)
                    a.pop("last_ip_network", None)
            if not isinstance(d.get("user"), str) or not NAME_RE.fullmatch(d["user"]):
                d["user"] = DEFAULT_USER
            port = d.get("port")
            if type(port) is not int or not 1 <= port <= 65535:
                d["port"] = 22
            id_files = d.get("identity_files")
            d["identity_files"] = [str(f) for f in id_files][:8] if isinstance(id_files, list) else []
            if not isinstance(d.get("name"), str) or not d["name"]:
                d["name"] = d["alias"]
            if d.get("identity") or any(a.get("last_ok") for a in d["addresses"]):
                # Files from before the flag existed: it had an identity (or a connection that
                # worked, which saved one). Kept from now on, whatever happens to its addresses.
                d["identity_established"] = True
            return isinstance(d.get("id"), str) and NAME_RE.fullmatch(d["id"]) is not None
        except (KeyError, TypeError, DeviceError):
            return False

    def cant_change(self):
        """Why the list can't be changed now, or None."""
        with self.lock:
            self.load()  # a file that can't be read any more may look the same as before
            return self._cant_change()

    def _cant_change(self):
        if self.problem and self.problem != frame_host.DAMAGED:
            return f"Your list of headsets can't be read, so nothing was changed in it: {self.path} ({self.problem})"
        return None

    def save(self):
        """Raises DeviceError if that can't be done. A change that the user didn't ask for is dropped instead: the app
        makes it again when it's due."""
        with self.lock:
            if self._depth > 1:
                return  # part of a larger change, which is saved as a whole
            why = self._cant_change() or self._replace()
            if why and self._asked:
                raise DeviceError(why)
            self._unsaved = self._unsaved or bool(why)

    def _note_pin(self, path, stamp, old=None, previous=None, phase=None):
        """Publish intent before touching either name, then record the exact installed file.
        Renaming or linking changes ctime, so only the second stamp includes it. Keep all
        earlier seeds in the same transaction until the registry publishes its token."""
        if not self._pending_pins:
            self.data["pin_commit"] = secrets.token_hex(16)
        self._pending_pins[path.name] = (path.name, stamp, old.name if old else None, previous)
        if phase:
            self._pending_pins[path.name] += (phase,)
        token, entries = self.data["pin_commit"], list(self._pending_pins.values())
        tmp = self._pin_journal.with_suffix(".pins.tmp")
        try:
            tmp.write_text(json.dumps([token, entries]), encoding="utf-8")
            os.replace(tmp, self._pin_journal)
        finally:
            tmp.unlink(missing_ok=True)

    def _save_pins(self):
        self.save()
        if self._pending_pins and not self._unsaved:
            with contextlib.suppress(OSError):
                self._pin_journal.unlink()

    def _finish_pins(self):
        """Under the registry lock. Only undo the exact files this save installed, never a later edit."""
        if _pin_stamp(self._pin_journal) is None:
            return
        try:
            raw = self._pin_journal.read_bytes()
        except FileNotFoundError:
            return
        if self.blind or self._cant_change():
            raise OSError("Waiting for the list of headsets to check saved keys")
        try:
            token, entries = json.loads(raw)
            if token != self.data.get("pin_commit"):
                for did, stamp, old, previous, *phase in entries:
                    if not NAME_RE.fullmatch(did) or (old and not re.fullmatch(r"\.seed-[a-z0-9_]+\.old", old)):
                        raise ValueError
                    path = known_hosts(did)
                    current = _pin_stamp(path)
                    if len(stamp) not in (5, 7, 8) or (old and len(previous) not in (7, 8)):
                        raise ValueError
                    if current is None:
                        if not old or phase != ["moving"]:
                            continue
                        stage = path.with_name(old[:-4])
                        evidence = _pin_stamp(stage)
                        if not evidence or evidence[:-1] != tuple(stamp[:7]):
                            continue  # no proof that we left the active name vacant
                    elif current[:len(stamp)] != tuple(stamp):
                        continue
                    elif len(stamp) == 5 and [hashlib.sha256(path.read_bytes()).hexdigest()] != phase:
                        # Old interrupted copy. Neither trust a prefix nor overwrite an ambiguous edit.
                        raise OSError("Can't recover an incomplete saved headset key")
                    if old:
                        original = path.with_name(old)
                        saved = _pin_stamp(original)
                        if not saved or saved[:len(previous)] != tuple(previous):
                            raise OSError("The previous headset key changed during recovery")
                        if current is None:
                            _rename_new_pin(original, path)
                            with contextlib.suppress(OSError):
                                stage.unlink()
                        else:
                            os.replace(original, path)
                    else:
                        path.unlink()
        except (ValueError, TypeError, RecursionError) as exc:
            raise OSError("Couldn't read the saved key recovery record") from exc
        self._pin_journal.unlink()

    def pins_ready(self):
        """Never use or learn a key from an interrupted save before reconciling it."""
        with self.lock:
            try:
                if not self._depth and _pin_stamp(self._pin_journal) is not None:
                    with self._changing(asked=False):
                        pass  # reload and reconcile under the same lock as the writer
                return True
            except OSError:
                return False

    def pin_snapshot(self):
        """Hold the writer lock from reconciliation through the last dependent read."""
        return self._changing(asked=False)

    def settle_pin(self, device_id, *, private=False):
        """Record only the key we read under the lock, including any permission change."""
        with self.pin_snapshot():
            try:
                current = self._find(device_id)
            except DeviceError:
                return
            if private and not pinned(device_id):
                return
            fps = [f for _, f in pinned_keys(device_id)][:8]
            if fps and (current.get('identity') != fps or not current.get('identity_established')):
                if private:
                    frame_host.make_private(known_hosts(device_id))
                self.record_identity(device_id, fps)
                self.save()  # the nested record_identity defers to this transaction

    def keys_for_comparison(self, device_id):
        """Check again under the writer lock after a slow lookup."""
        try:
            with self._changing(asked=False):
                return pinned_keys(device_id)
        except OSError as exc:
            raise DeviceError(PIN_RECOVERY) from exc

    def _replace(self):
        """-> why devices.json wasn't written, or None."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            kept = frame_host.before_saving(self.path, frame_host.DAMAGED if self._dropped else self.problem)
            if kept:
                self.data["damaged_copy"], self.data["damaged_seen"] = kept.name, False
            elif self._asked:
                self.data.pop("damaged_seen", None)  # they have changed something since: the page has said it
            recovery = self._pending_recovery
            if recovery is None and (kept or not self._stamp):
                # Something else (e.g. a network change) was saved before the import.
                recovery = self._recovery()
            if recovery is not None:
                lost, _, state = recovery
                if state:
                    self.data["unassigned"] = state
                if state == "pending" and lost:
                    # A later copy of the config may bring back another alias.
                    # Keep the candidate until an import or confirmation matches it.
                    self.data["lost"] = sorted(lost)
                    for d in self.data["devices"]:
                        if d["alias"] in lost and isinstance(d.get("identity"), list):
                            self._match_saved_keys(d["identity"])
                elif lost:
                    self.data["lost"] = sorted(lost.difference(d["alias"] for d in self.data["devices"]))
        except (OSError, frame_host.CantReplace) as e:
            return f"Your list of headsets can't be changed: {e}"
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
            now = None
            with contextlib.suppress(FileNotFoundError):
                now = self._file_stamp()
            if now != self._stamp:
                return "Another program has just changed your list of headsets, so nothing was changed in it. Try again."
            # The rename commits both the registry and the pins. No fallible
            # lookup after it may send just the pins down the rollback path.
            stamp = self._registry_stamp(tmp)
            os.replace(tmp, self.path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        self._stamp, self.problem, self._dropped = stamp, None, False
        return None

    def left_over(self):
        """Unresolved saved fingerprints by original headset id, even for a well-formed older list."""
        ids = {d["id"] for d in self.data["devices"]}
        folder = ssh_dir() / PIN_DIR
        try:
            files = [p for p in folder.iterdir() if p.name not in ids and not p.name.startswith(".")]
        except FileNotFoundError:
            if os.path.lexists(folder):
                raise
            return {}
        matched = self.data.get("matched_keys")
        remaining = {}
        for path in files:
            keys = [f for _, f in pinned_keys(path.name)] if path.is_file() else []
            if not keys or not isinstance(matched, dict) or matched.get(path.name) != keys:
                remaining[path.name] = keys
        return remaining

    def _match_saved_keys(self, fingerprints):
        # Keep the original files intact. Remember the exact records that matched
        # so a later change to the headset's key doesn't reopen an old recovery.
        remaining = self.left_over()
        matched = {name: keys for name, keys in remaining.items() if any(f in fingerprints for f in keys)}
        if not matched:
            return
        if not isinstance(self.data.get("matched_keys"), dict):
            self.data["matched_keys"] = {}
        self.data["matched_keys"].update(matched)
        if len(matched) == len(remaining):
            self.data.pop("unassigned", None)
            # Keep any aliases whose config blocks haven't returned yet.
            lost = self.data.get("lost")
            if isinstance(lost, list):
                known = {d["alias"] for d in self.data["devices"]}
                self.data["lost"] = [a for a in lost if isinstance(a, str) and a not in known]

    def _recovery(self, blocks=None):
        """Missing aliases, allowed fingerprints and whether the keys are still unassigned."""
        pending = self.data.get("lost")
        lost = {a for a in pending if isinstance(a, str)} if isinstance(pending, list) else set()
        remaining = self.left_over()
        state = self.data.get("unassigned")
        if not remaining:
            return lost, [], None
        # Blocks may be restored in stages. A save with no blocks mustn't forget
        # the keys, nor can one remaining alias resolve an earlier ambiguity.
        if blocks is None:
            blocks = parse_blocks(read_config(self.config, to_edit=True))
        known = {d["alias"] for d in self.data["devices"]}
        lost.update(b["alias"] for b in blocks if b["alias"] not in known)
        if state == "ambiguous" or len(remaining) > 1 or len(lost) > 1:
            return lost, [], "ambiguous"
        keys = next(iter(remaining.values())) if lost else []
        return lost, keys, "pending"

    def recorded_keys(self, alias):
        """None for a new headset, [] if the user needs to check its key."""
        with self.lock:
            device = next((d for d in self.data["devices"] if d["alias"] == alias), None)
            if device:
                if not identity_established(device):
                    return None
                listed = device.get("identity")
                return listed if isinstance(listed, list) else []
            try:
                lost, keys, _ = self._recovery()
                return keys if alias in lost else None
            except OSError:
                return []  # wait for the files before treating it as a first connection

    def may_have_had(self, alias):
        """Whether a headset that isn't in the list may have been in it before the file was damaged or went away. One that
        ~/.ssh/config doesn't have is only known about while the file is still damaged."""
        with self.lock:
            try:
                lost, _, _ = self._recovery()
                if alias in lost:
                    return True
                set_up = any(b["alias"] == alias for b in parse_blocks(read_config(self.config)))
                return bool(self.problem or self._dropped) and set_up or bool(self.problem) and bool(self.left_over())
            except OSError:
                return True

    def _refresh(self):
        """Pick up what another Frame Control server saved (the app and a standalone
        server can share devices.json)."""
        with self.lock:
            try:
                if self._file_stamp() != self._stamp and \
                        not (frame_host.WINDOWS and self.problem and time.monotonic() - self._looked < 1):  # it's slow there
                    self.load()
            except OSError:
                pass

    @contextlib.contextmanager
    def _changing(self, asked=True):
        """Every change holds this registry's lock and a lock file shared with other
        processes, and starts from what's on disk, so no server saves over another's
        change. Nested calls (sync_from_config adding a device) share the outer one.
        If it can't be saved, nothing of it stays. asked: the user is waiting for it (save)."""
        with self.lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            with self._writers, file_lock(self.path.with_name(self.path.name + ".lock")):
                self.load()
                self._finish_pins()
                if asked and (why := self._cant_change()):
                    raise DeviceError(why)
                before = copy.deepcopy(self.data)
                self._pending_pins = {}
                self._depth, self._asked, self._unsaved = 1, asked, False
                try:
                    yield
                    if self._unsaved:
                        self.data = before
                except BaseException:
                    self.data = before
                    raise
                finally:
                    self._depth, self._asked = 0, True

    def snapshot(self):
        self._refresh()
        with self.lock:
            return copy.deepcopy(self.data)

    # -- lookups --
    def devices(self):
        self._refresh()
        with self.lock:
            return copy.deepcopy(self.data["devices"])

    def _find(self, device_id):
        for d in self.data["devices"]:
            if d["id"] == device_id:
                return d
        raise DeviceError(self._cant_change() if self.blind else "No such headset (it may have been removed)")

    def get(self, device_id):
        self._refresh()
        with self.lock:
            return copy.deepcopy(self._find(device_id))

    def by_alias(self, alias):
        self._refresh()
        with self.lock:
            return next((copy.deepcopy(d) for d in self.data["devices"] if d["alias"] == alias), None)

    def active(self):
        self._refresh()
        with self.lock:
            return self.data.get("active")

    def emptied(self):
        self._refresh()
        with self.lock:
            return bool(self.data.get("emptied")) and not self.data["devices"]

    def set_active(self, device_id):
        with self._changing():
            self._find(device_id)
            self.data["active"] = device_id
            self.save()

    # -- devices --
    def add_device(self, alias, name=None, user=DEFAULT_USER, port=22, hosts=(), identity_files=()):
        if not isinstance(hosts, (list, tuple, set)):
            raise DeviceError("The hosts list must be a list of addresses")
        if not isinstance(identity_files, (list, tuple, set)):
            raise DeviceError("The identity files must be a list of paths")
        with self._changing():
            check_alias(alias)
            if any(d["alias"] == alias for d in self.data["devices"]):
                raise DeviceError(f"There's already a headset with the alias {alias}")
            ids = {d["id"] for d in self.data["devices"]}
            device_id = secrets.token_hex(4)
            while device_id in ids:
                device_id = secrets.token_hex(4)
            d = {"id": device_id, "name": check_text(name or ("Steam Frame" if alias == "frame" else alias), "name"),
                 "alias": alias, "user": check_user(user or DEFAULT_USER), "port": check_port(port),
                 "identity_files": [str(f) for f in identity_files][:8], "addresses": [], "config_host": None,
                 "added": time.time()}
            for host in hosts:
                if host:
                    addr = new_address(host)
                    if not any(a["host"] == addr["host"] for a in d["addresses"]):
                        if len(d["addresses"]) >= 32:
                            raise DeviceError("That's enough addresses for one headset")
                        d["addresses"].append(addr)
            self.data["devices"].append(d)
            self.data.pop("emptied", None)
            if not self.data.get("active"):
                self.data["active"] = device_id
            self.save()
            return copy.deepcopy(d)

    def update_device(self, device_id, name=None, user=None, port=None):
        """-> the device after the change. The caller mirrors user and port into ~/.ssh/config."""
        with self._changing():
            d = self._find(device_id)
            # Check everything first: a rejected edit changes nothing.
            name = None if name is None else (check_text(name, "name") or d["alias"])
            user = None if user is None else check_user(user)
            port = None if port is None else check_port(port)
            d.update({k: v for k, v in (("name", name), ("user", user), ("port", port)) if v is not None})
            self.save()
            return copy.deepcopy(d)

    def remove_device(self, device_id):
        """Forget a headset. Its ~/.ssh/config block (if kept) isn't imported again
        unless Set Up Connection changes it."""
        with self._changing():
            d = self._find(device_id)
            self.data["devices"].remove(d)
            self.data.setdefault("dismissed", {})[d["alias"]] = d.get("config_host") or ""
            if not self.data["devices"]:
                self.data["emptied"] = True  # removed on purpose: don't fall back to the `frame` alias
            if self.data.get("active") == device_id:
                self.data["active"] = self.data["devices"][0]["id"] if self.data["devices"] else None
            self.save()
            return d

    # -- addresses --
    def _addr(self, d, host):
        for a in d["addresses"]:
            if a["host"] == host:
                return a
        raise DeviceError(f"{host} isn't one of this headset's addresses")

    def add_address(self, device_id, host, kind=None, label="", first=False):
        """Add an address at the end of the list, or at the front (first=True), where the
        user's order makes it win over the others that work on the same network."""
        with self._changing():
            d = self._find(device_id)
            a = new_address(host, kind, label)
            if any(x["host"] == a["host"] for x in d["addresses"]):
                raise DeviceError(f"{a['host']} is already on the list")
            if len(d["addresses"]) >= 32:
                raise DeviceError("That's enough addresses for one headset")
            d["addresses"].insert(0 if first else len(d["addresses"]), a)
            self.save()
            return copy.deepcopy(a)

    def update_address(self, device_id, host, new_host=None, kind=None, label=None):
        with self._changing():
            d = self._find(device_id)
            a = self._addr(d, host)
            # Check everything first: a rejected edit changes nothing.
            if new_host is not None:
                new_host = check_host(new_host)
            moved = new_host is not None and new_host != a["host"]
            if moved and any(x["host"] == new_host for x in d["addresses"]):
                raise DeviceError(f"{new_host} is already on the list")
            kind = None if kind is None else check_kind(kind)
            label = None if label is None else check_text(label, "label")
            if moved:
                a.update(host=new_host, networks=[], last_ok=None, last_rtt_ms=None)  # a new place: learn again
                a.pop("last_ip", None)
                a.pop("last_ip_network", None)
            if kind is not None:
                a["kind"] = kind
            if label is not None:
                a["label"] = label
            self.save()
            return copy.deepcopy(a)

    def remove_address(self, device_id, host):
        with self._changing():
            d = self._find(device_id)
            d["addresses"].remove(self._addr(d, host))
            self.save()

    def move_address(self, device_id, host, delta):
        if isinstance(delta, bool):
            raise DeviceError("The move offset must be a number")
        try:
            delta = int(delta)
        except (TypeError, ValueError):
            raise DeviceError("The move offset must be a number") from None
        with self._changing():
            d = self._find(device_id)
            a = self._addr(d, host)
            i = d["addresses"].index(a)
            j = max(0, min(len(d["addresses"]) - 1, i + delta))
            d["addresses"].insert(j, d["addresses"].pop(i))
            self.save()

    def record_success(self, device_id, host, network_id, rtt_ms, ip=None):
        """Learn: this address worked on this network."""
        net_id = network_id if isinstance(network_id, str) and network_id else None
        with self._changing(asked=False):
            try:
                a = self._addr(self._find(device_id), host)
            except DeviceError:
                return
            if net_id and net_id not in a["networks"]:
                a["networks"] = (a["networks"] + [net_id])[-16:]
            a["last_ok"] = time.time()
            a["last_rtt_ms"] = rtt_ms
            if ip and frame_network.valid_ip(ip) and net_id:
                a["last_ip"] = ip
                a["last_ip_network"] = net_id
            self._find(device_id)["identity_established"] = True  # survives editing the address away
            self.save()

    def trust_identity(self, device_id, scan):
        """Recheck the route, install its key and save the matching identity under one lock."""
        with self._changing():
            d = self._find(device_id)
            if (d["port"], d["user"]) != (scan["port"], scan["user"]) or \
                    scan["host"] not in [a["host"] for a in d["addresses"]]:
                raise DeviceError("The headset's address, port or user changed since its key was read. "
                                  "Check its key again")
            with replacing_pin(device_id, [(scan["type"], scan["blob"])], journal=self._note_pin):
                self.record_identity(device_id, [scan["fingerprint"]], asked=True)
                self._save_pins()  # nested registry changes leave saving to the outer operation

    def record_identity(self, device_id, fingerprints, asked=False):
        """Remember the fingerprints of the key saved for a headset, so that losing the pin
        file later can't turn into trusting whatever answers (identity_established)."""
        if not isinstance(fingerprints, (list, tuple, set)):
            return
        fingerprints = [f for f in fingerprints if isinstance(f, str) and f.startswith("SHA256:")][:8]
        if not fingerprints:
            return
        with self._changing(asked):
            try:
                d = self._find(device_id)
            except DeviceError:
                return
            if d.get("identity") != fingerprints or not d.get("identity_established") or (asked and self.data.get("unassigned")):
                d["identity"] = fingerprints
                d["identity_established"] = True
                if self.data.get("unassigned"):
                    with contextlib.suppress(OSError):  # otherwise leave recovery pending
                        self._match_saved_keys(fingerprints)
                self.save()

    def undismiss(self, alias):
        """Set Up Connection is about to run for this alias: import its block again."""
        if not isinstance(alias, str):
            return
        with self._changing():
            if self.data.get("dismissed", {}).pop(alias, None) is not None:
                self.save()

    def set_config_host(self, device_id, host):
        with self._changing(asked=False):
            try:
                self._find(device_id)["config_host"] = host
            except DeviceError:
                return
            self.save()

    # -- networks --
    def record_network(self, net):
        """Remember a network we've seen (for naming it), keeping its user-given name."""
        if not isinstance(net, dict):
            return
        net_id = net.get("id")
        if not isinstance(net_id, str) or not net_id:
            return
        with self._changing(asked=False):
            known = self.data["networks"].get(net_id)
            if not isinstance(known, dict):
                known = {"name": ""}
            prev_seen = known.get("last_seen")
            stale = (not isinstance(prev_seen, (int, float)) or isinstance(prev_seen, bool)
                     or time.time() - prev_seen > 3600)
            changed = (known.get("ssid") != (net.get("ssid") or known.get("ssid"))
                       or stale or "gateway" not in known)
            known.update(ssid=net.get("ssid") or known.get("ssid"), gateway=net.get("gateway"), wifi=net.get("wifi"),
                         gateway_mac=net.get("gateway_mac"), last_seen=time.time())
            self.data["networks"][net_id] = known
            if changed:
                self.save()

    def name_network(self, network_id, name):
        with self._changing():
            if not isinstance(network_id, str) or not isinstance(self.data["networks"].get(network_id), dict):
                raise DeviceError("That network hasn't been seen")
            self.data["networks"][network_id]["name"] = check_text(name, "network name")
            self.save()

    def network_name(self, net):
        """What to call a network: the name given to it, its Wi-Fi name, or its router."""
        if not isinstance(net, dict) or not net:
            return "No network"
        self._refresh()
        net_id = net.get("id")
        with self.lock:
            known = self.data["networks"].get(net_id) if isinstance(net_id, str) else None
            if not isinstance(known, dict):
                known = {}
        if known.get("name"):
            return known["name"]
        ssid = net.get("ssid") or known.get("ssid")
        if ssid:
            return ssid
        if net.get("gateway"):
            return f"{'Wi-Fi' if net.get('wifi') else 'Network'} via {net['gateway']}"
        return "No network"

    # -- ~/.ssh/config --
    def sync_from_config(self, seed=True):
        """Import managed blocks we don't know yet, and pick up a HostName that Set Up
        Connection changed since we last looked. -> True if anything changed,
        None if it couldn't be looked at or saved now."""
        if self.cant_change():
            return None
        try:
            blocks = parse_blocks(read_config(self.config, to_edit=True))
        except OSError:
            return None  # it isn't empty, and may be readable later without having changed
        for b in blocks:
            if not b["port_set"]:
                # No Port in the block: another Host entry may give one (ssh uses the first).
                b["port"] = effective_port(b["alias"], self.config or ssh_config())
        changed, seeded = False, []
        with self._changing(asked=False):
            if self._cant_change():
                return None
            try:
                changed = self._import(blocks, seed, seeded)
                if changed:
                    self._save_pins()
            except BaseException:
                self._unsaved = True
                raise
            finally:
                self._pending_recovery = None
                unsaved = self._unsaved
                if unsaved:
                    for path, installed in seeded:
                        # Even on an existing headset, a key for an unsaved address
                        # doesn't belong to the old one. Leave later edits alone.
                        try:
                            unchanged = installed is not None and _pin_stamp(path) == installed
                        except OSError:
                            continue  # can't identify this file, still check the rest
                        if unchanged:
                            path.unlink(missing_ok=True)
        return None if unsaved else changed

    def _import(self, blocks, seed, seeded):
        """sync_from_config()'s change. seeded records only files created by this import."""
        changed = False
        try:
            known = {d["alias"] for d in self.data["devices"]}
            lost, recovered = set(), []
            if any(b["alias"] not in known for b in blocks):
                self._pending_recovery = self._recovery(blocks)
                lost, recovered, _ = self._pending_recovery
        except OSError:
            self._unsaved = True
            return False
        first = not self.data["devices"] and not self.data.get("active")
        for b in blocks:
            try:
                host = check_host(b["hostname"]) if b["hostname"] else None
            except DeviceError:
                host = None
            user = b["user"] if b["user"] and NAME_RE.fullmatch(b["user"]) else DEFAULT_USER
            d = next((x for x in self.data["devices"] if x["alias"] == b["alias"]), None)
            dismissed = self.data.get("dismissed", {})
            if d is None and b["alias"] in dismissed:
                if dismissed[b["alias"]] == (host or ""):
                    continue  # removed on the Devices tab; unchanged since
                del dismissed[b["alias"]]
            if d is None:
                try:
                    d = self._find(self.add_device(b["alias"], user=user, port=b["port"],
                                                   identity_files=b["identity_files"])["id"])
                except DeviceError:
                    continue
                if host:
                    d["addresses"].append(dict(new_address(host), label="From Set Up Connection"))
                d["config_host"] = host
                changed, own = True, None
                if b["alias"] in lost:
                    d["identity_established"] = True  # so it isn't trusted like a new one: Check its key
                    own = recovered
                if seed and host and seed_pin(d["id"], [host], b["port"], known=own, seeded=seeded, journal=self._note_pin):
                    d["identity"] = [f for _, f in pinned_keys(d["id"])][:8] or d.get("identity")
                    d["identity_established"] = True
            elif host and host != d.get("config_host"):
                # Set Up Connection ran again and found the headset somewhere new.
                d["config_host"] = host
                if not any(a["host"] == host for a in d["addresses"]):
                    d["addresses"].insert(0, dict(new_address(host), label="From Set Up Connection"))
                if seed and seed_pin(d["id"], [host], b["port"], known=self.recorded_keys(d["alias"]),
                                     seeded=seeded, journal=self._note_pin) and not d.get("identity"):
                    d["identity"] = [f for _, f in pinned_keys(d["id"])][:8] or None
                    d["identity_established"] = True
                changed = True
            if d.get("config_login") != [user, b["port"]]:
                # Set Up Connection (or an edit) changed who to log in as, or the port.
                if d.get("config_login") is not None and [d["user"], d["port"]] != [user, b["port"]]:
                    d["user"], d["port"] = user, b["port"] if 1 <= b["port"] <= 65535 else d["port"]
                d["config_login"] = [user, b["port"]]
                changed = True
            if d["identity_files"] != b["identity_files"] and b["identity_files"]:
                d["identity_files"] = b["identity_files"][:8]
                changed = True
            d["managed"] = True
        aliases = {b["alias"] for b in blocks}
        for d in self.data["devices"]:
            d["managed"] = d["alias"] in aliases
        if first:
            # First import: the headset the app used before is `frame`, even if Set Up
            # Connection put another block above it.
            frame = next((d for d in self.data["devices"] if d["alias"] == "frame"), None)
            if frame and self.data.get("active") != frame["id"]:
                self.data["active"] = frame["id"]
                changed = True
        return changed
