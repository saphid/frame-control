"""Connect this computer to the Steam Frame: find it, create keys, add a `Host frame`
alias to ~/.ssh/config and get a key onto the headset. It first asks Valve's
SteamOS devkit service (port 32000) to pair, which needs only a tap on the
headset; if that service isn't there or says no, it copies the key over SSH,
asking for the Developer Mode password once. Cross-platform setup used on
macOS, Linux, and Windows. scripts/connect.sh runs it too, if there is a Python for it.
Idempotent.

Usage: python3 ui/frame_connect.py [--alias NAME] [--user NAME] [HOST_OR_IP[:PORT] or [IPV6]:PORT]
Env:   FRAME_USER (default steamos), FRAME_ALIAS (default frame; --alias wins, for
       terminals that don't pass the environment on, like Windows' `start`)
"""
import base64
import contextlib
import http.client
import io
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# The app runs this with python -I, which leaves the script's folder off sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import frame_devices  # noqa: E402
import frame_host  # noqa: E402

FRAME_USER = os.environ.get("FRAME_USER", "steamos")
USER_FROM_ENV = "FRAME_USER" in os.environ
FRAME_ALIAS = os.environ.get("FRAME_ALIAS", "frame")
# $FRAME_CONTROL_SSH_DIR in tests, as frame_devices.ssh_dir(), so they never touch the real one.
SSH_DIR = Path(os.environ.get("FRAME_CONTROL_SSH_DIR") or Path.home() / ".ssh")
KEY = SSH_DIR / "id_ed25519_frame"
# The devkit service only accepts ssh-rsa keys (write_key in Valve's
# steamos-devkit-service), so pairing uses a second key next to the ed25519 one.
DEVKIT_KEY = SSH_DIR / "id_rsa_frame_devkit"
CONFIG = SSH_DIR / "config"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Both go into ~/.ssh/config, so nothing that could add a line or a directive.
for _name, _value in (("FRAME_ALIAS", FRAME_ALIAS), ("FRAME_USER", FRAME_USER)):
    if not NAME_RE.fullmatch(_value):
        sys.exit(f"{_name} must be a plain name, not {_value!r}")
BEGIN = f"# >>> steam-frame ({FRAME_ALIAS}) >>>"
END = f"# <<< steam-frame ({FRAME_ALIAS}) <<<"

# Appends the key from stdin unless it's already there. base64 keeps it intact
# through Windows' command-line quoting.
ADD_KEY = """umask 077
mkdir -p ~/.ssh
k=$(cat)
grep -qxF "$k" ~/.ssh/authorized_keys 2>/dev/null || printf '%s\\n' "$k" >> ~/.ssh/authorized_keys
"""
ADD_KEY_CMD = 'sh -c "$(echo %s | base64 -d)"' % base64.b64encode(ADD_KEY.encode()).decode()


def say(msg):
    print(msg, flush=True)


# --- Valve's SteamOS devkit pairing (steamos-devkit-service on the headset). HTTP on
# port 32000: GET /properties.json names the user to log in as; POST /register with
# "ssh-rsa <key> <comment> <magic>" shows an approve prompt in the headset (the
# comment is what it displays, 30 s to answer), then installs the key and turns sshd on.
# The prompt only appears while Steam is on Settings > Developer > Pair new host;
# otherwise /register answers 403 "please put the Steam client in pairing mode".

DEVKIT_PORT = 32000
DEVKIT_SERVICE = "_steamos-devkit._tcp"
MAGIC_PHRASE = "900b919520e4cf601998a71eec318fec"  # fixed token Valve's client appends
REGISTER_TIMEOUT = 60
PAIRING_MODE_WAIT = 120  # seconds to keep asking while the user opens "Pair new host"
DEVKIT_MAX_BYTES = 65536


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        body = io.BytesIO(f"unexpected redirect (HTTP {code})".encode("ascii"))
        raise urllib.error.HTTPError(req.full_url, code, f"unexpected redirect ({msg})", headers, body)


# A LAN host: never go through an HTTP(S)_PROXY from the environment, and never follow redirects.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def key_comment(node):
    """"frame-control@<short host name>" as one word: the headset splits the body on spaces."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", (node or "").split(".")[0]).strip("-.") or "computer"
    return f"frame-control@{name}"


def register_body(pub, comment):
    fields = pub.split()
    if len(fields) < 2 or fields[0] != "ssh-rsa":
        raise ValueError("the devkit service only takes ssh-rsa keys")
    return f"ssh-rsa {fields[1]} {comment} {MAGIC_PHRASE}\n"


def parse_login(raw):
    """The `login` from /properties.json if it's a plain user name, else None. "root"
    means several users are configured and Valve's client switches between them; we
    can't, so it counts as no answer."""
    props = json.loads(raw)
    if not isinstance(props, dict):
        raise ValueError("properties.json isn't a JSON object")
    login = props.get("login")
    if isinstance(login, str) and NAME_RE.fullmatch(login) and login != "root":
        return login
    return None


def devkit_error(status, raw):
    """A readable reason from a failed /register: its {"error": ...} JSON, or the text."""
    text = raw.decode("utf-8", "replace").strip()
    try:
        err = json.loads(text).get("error")
    except (ValueError, AttributeError):
        err = None
    return str(err or text or f"HTTP {status}")[:300]


def devkit_url(host, port, path):
    if ":" in host:
        return f"http://[{host.replace('%', '%25')}]:{port}{path}"
    return f"http://{host}:{port}{path}"


def why(e):
    return str(getattr(e, "reason", None) or e)


def _read_bounded(resp, limit=DEVKIT_MAX_BYTES):
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"devkit response exceeded {limit} bytes")
    return data


def fetch_login(host, port=DEVKIT_PORT, timeout=5):
    """GET /properties.json. Raises OSError (HTTP errors included) or ValueError."""
    with _opener.open(devkit_url(host, port, "/properties.json"), timeout=timeout) as r:
        return parse_login(_read_bounded(r))


def register(host, body, port=DEVKIT_PORT, timeout=REGISTER_TIMEOUT):
    """POST /register, which waits while someone answers the prompt. -> (ok, message)"""
    req = urllib.request.Request(devkit_url(host, port, "/register"), data=body.encode("ascii"),
                                 headers={"Content-Type": "text/plain"}, method="POST")
    try:
        with _opener.open(req, timeout=timeout) as r:
            return True, _read_bounded(r).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as e:
        with e:
            return False, devkit_error(e.code, e.read(DEVKIT_MAX_BYTES))
    except (OSError, http.client.HTTPException, ValueError) as e:
        return False, f"no answer ({why(e)})"


def devkit_pair(host, pub, comment, port=DEVKIT_PORT, on_login=None):
    """The password-free route. -> None once paired, else the reason, which means: fall
    back to copying the key with the password. on_login(user) runs before the prompt
    with the login properties.json names, so the fallback uses that user too."""
    try:
        login = fetch_login(host, port)
    except (OSError, http.client.HTTPException, ValueError) as e:
        return f"devkit service not reachable on port {port}: {why(e)}"
    if login and on_login:
        on_login(login)
    say("    In the headset: Steam Settings > Developer > Pair new host, then approve the request")
    try:
        body = register_body(pub, comment)
    except ValueError as e:
        return f"devkit pairing failed: {e}"
    ok, msg = register(host, body, port)
    # The headset refuses at once unless Steam is on its "Pair new host" screen
    # (verified on a Frame, 2026-09-26), so keep asking while the user opens it.
    deadline = time.monotonic() + PAIRING_MODE_WAIT
    while not ok and "pairing mode" in msg and time.monotonic() < deadline:
        time.sleep(3)
        ok, msg = register(host, body, port)
    return None if ok else f"devkit pairing failed: {msg}"


def join_port(host, port):
    """One text for an address, which split_port reads back: "host", "host:2222" or "[fd00::5]:2222"."""
    if port == 22:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def split_port(arg):
    """"host:2222" -> ("host", 2222), "[fd00::5]:2222" -> ("fd00::5", 2222); anything else, a
    plain IPv6 address too, keeps port 22."""
    if arg.startswith("[") and arg.endswith("]"):
        return arg[1:-1], 22
    host, sep, port = arg.rpartition(":")
    bracketed = host.startswith("[") and host.endswith("]")
    if bracketed:
        host = host[1:-1]
    if sep and host and port.isascii() and port.isdigit() and (bracketed or ":" not in host):
        num = int(port)
        if 1 <= num <= 65535:
            return host, num
        raise ValueError(f"port must be 1-65535, not {port}")
    return arg, 22


def port_open(host, port=22, timeout=3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, UnicodeError):
        return False


def reachable(host, port):
    """sshd, or the devkit service, which turns sshd on once a pairing is approved."""
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return port_open(host, port) or port_open(host, DEVKIT_PORT)


# --- Finding the Frame, in the order of docs/finding-the-frame.md. The system's own mDNS
# tool is asked first: dns-sd (macOS; Bonjour for Windows) or avahi-browse (Linux). Without
# one, or when it finds nothing, frame_mdns asks the network itself.

def run_for(args, seconds):
    """What a command printed within `seconds`; dns-sd never exits by itself."""
    try:
        out = subprocess.run(args, capture_output=True, timeout=seconds).stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout
    except OSError:
        out = b""
    return (out or b"").decode("utf-8", "replace")


def parse_dns_sd_browse(text):
    """Instance names from `dns-sd -B _steamos-devkit._tcp`, deduplicated, in order."""
    pat = re.compile(r"\sAdd\s+\d+\s+\d+\s+\S+\s+" + re.escape(DEVKIT_SERVICE) + r"\.\s+(.+?)\s*$")
    names = []
    for line in text.splitlines():
        m = pat.search(line)
        if m and m.group(1) not in names:
            names.append(m.group(1))
    return names


def parse_dns_sd_resolve(text):
    """The target host from `dns-sd -L` ("... can be reached at frame.local.:32000")."""
    m = re.search(r"can be reached at (\S+?)\.?:\d+", text)
    return m.group(1) if m else None


def parse_avahi(text):
    """Host names, then IPv4 addresses, from `avahi-browse -rpt` resolved ("=") lines."""
    names, addrs = [], []
    for line in text.splitlines():
        f = line.split(";")
        if len(f) >= 9 and f[0] == "=" and f[2] == "IPv4":
            names.append(f[6])
            addrs.append(f[7])
    return list(dict.fromkeys(names + addrs))


def discover_devkit():
    dns_sd = shutil.which("dns-sd") or ("/usr/bin/dns-sd" if frame_host.MAC and os.access("/usr/bin/dns-sd", os.X_OK) else None)
    if dns_sd:
        hosts = []
        for name in parse_dns_sd_browse(run_for([dns_sd, "-B", DEVKIT_SERVICE, "local."], 3))[:4]:
            host = parse_dns_sd_resolve(run_for([dns_sd, "-L", name, DEVKIT_SERVICE, "local."], 2))
            if host and host not in hosts:
                hosts.append(host)
        return hosts
    avahi = shutil.which("avahi-browse")
    if avahi:
        return parse_avahi(run_for([avahi, "-rpt", DEVKIT_SERVICE], 5))
    return []


HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:%-]*")


def is_devkit(host, port=DEVKIT_PORT, timeout=5):
    """Whether a SteamOS devkit service answers at host, as it does on a Frame in Developer Mode:
    its properties.json names a login. Anything else on that port (or a reply that can't be read,
    nested past Python's limit included) is not one."""
    try:
        with _opener.open(devkit_url(host, port, "/properties.json"), timeout=timeout) as r:
            props = json.loads(_read_bounded(r))
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    return isinstance(props, dict) and isinstance(props.get("login"), str)


def resolved_ips(host):
    """host's addresses, IPv4 first."""
    try:
        infos = socket.getaddrinfo(host, 22, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return list(dict.fromkeys(info[4][0] for info in sorted(infos, key=lambda info: info[0] != socket.AF_INET)))


def together(check, items):
    """check() of every item at once, in order, so one that doesn't answer can't hold up the rest."""
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(64, len(items))) as pool:
        return list(pool.map(check, items))


def ssh_ports(configured):
    """The SSH ports to look for a headset on: one set up on another port keeps it when its
    address changes."""
    try:
        port = split_port(configured)[1] if configured else 22
    except ValueError:
        port = 22
    return (port, 22) if port != 22 else (22,)


def usable(host, paired, ports=(22,)):
    """The addresses, [(host, port)], setup can go on with at host: every port that answers for
    a paired headset, since only one may have its key. Approving a first pairing turns SSH on,
    so until then the devkit service is enough."""
    found = [(host, port) for port in ports if port_open(host, port)]
    if paired:
        return found
    return found[:1] or ([(host, 22)] if is_devkit(host) else [])


def shown(host, port):
    return host if port == 22 else f"{host} port {port}"


def apart(ips, others):
    """Whether these may be two headsets' IPs: none in common, IPv4 or IPv6. It can still be one headset, but then
    it's only asked about once too often."""
    return bool(ips and others) and not set(ips) & set(others)


def advertised_headsets(paired, ports=(22,)):
    """[[(host, port), ...], ...]: for each advertised headset, its addresses that answer."""
    import frame_discovery  # it imports this file
    say(f"  - asking mDNS for {DEVKIT_SERVICE}")

    def candidates(service):
        host, ips = service["host"], service["ips"]
        # The name outlives a new DHCP lease, so it's used if this computer can look it up. A
        # paired headset's must lead to an IP announced with it.
        return ([host] if host and (not paired or not ips or set(resolved_ips(host)) & set(ips)) else []) + ips

    services = frame_discovery.discover_devkit()
    headsets = together(candidates, services)
    hosts = list(dict.fromkeys(h for headset in headsets for h in headset))
    answers = dict(zip(hosts, together(lambda h: usable(h, paired, ports), hosts)))
    for h in hosts:
        if not answers[h]:
            say(f"  - {h}: advertised, but SSH isn't reachable there")
    out = []
    for service, headset in zip(services, headsets):
        found = [at for h in headset for at in answers[h]]
        # One headset can be heard on several network cards, with other addresses on each.
        same = next((one for one in out if one[0] and one[0] == service["host"] and not apart(one[1], service["ips"])), None)
        if same:
            same[1].extend(service["ips"])
            same[2].extend(at for at in found if at not in same[2])
        elif found:
            out.append((service["host"], list(service["ips"]), found))
    return [found for _, _, found in out]


def named_addresses(paired, ports=(22,)):
    # A guessed name can land on any SSH server: a network whose DNS answers every name (a
    # wildcard record for a reverse proxy, say) sends "frame" there. So it must be a devkit.
    names = list(dict.fromkeys([f"{FRAME_ALIAS}.local", "frame.local", FRAME_ALIAS]))
    out = []
    for name, (ssh, devkit) in zip(names, together(lambda n: (usable(n, True, ports), is_devkit(n)), names)):
        if paired and ssh or devkit and not paired:
            out += ssh if paired else ssh[:1] or [(name, 22)]  # another Frame can have any of these names
            continue
        say(f"  - {name}: answers SSH, but no SteamOS devkit service there: not a Frame" if ssh else
            f"  - {name}: not resolvable, or port {ports[0]} closed")
    return out


# Exit code when a paired headset's saved key can't be used. Another address won't help, so main doesn't ask for one.
KEY_PROBLEM = 2


def known_name(host, port=22):
    """host as ssh writes it in known_hosts."""
    host = frame_devices.as_ssh_writes(host)
    return host if port == 22 else f"[{host}]:{port}"


def known_keys(host, port=22):
    """[(type, blob)] that ssh's known_hosts has for an address. Raises OSError if it can't be
    read, which isn't the same as having none."""
    path = SSH_DIR / "known_hosts"
    try:
        path.open("rb").close()
    except FileNotFoundError:
        return []
    r = frame_host.run_ssh(["ssh-keygen", "-F", known_name(host, port), "-f", str(path)],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                           errors="replace", timeout=5)
    if r.returncode not in (0, 1):  # 1: nothing saved for it
        raise OSError(f"ssh-keygen couldn't search {path}: {(r.stderr or '').strip()}")
    fields = [line.split() for line in (r.stdout or "").splitlines() if line and line[0] not in "#@"]
    return [(f[1], f[2]) for f in fields if len(f) >= 3]


def remember(host, port, user, keys):
    """After a login to a paired headset at this address: add its keys to ssh's known_hosts, as ssh does on
    a first connection, for `ssh ALIAS`. The file is the user's: whatever it has for the address stays.
    -> False if `ssh ALIAS` won't connect because of that."""
    if not keys:
        return True
    try:
        have = known_keys(host, port)
        if have:
            return any(key in have for key in keys) or key_login_works(host, port, user, None)
        make_ssh_dir()
        with open(SSH_DIR / "known_hosts", "a+b") as fh:
            lines = "".join(f"{known_name(host, port)} {kind} {blob}\n" for kind, blob in keys)
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    lines = "\n" + lines
            fh.write(lines.encode())
    except (OSError, subprocess.TimeoutExpired) as e:
        say(f"    couldn't add its SSH key to known_hosts, so `ssh {FRAME_ALIAS}` will ask about it: {e}")
    return True


def setup_registry():
    registry = frame_devices.Registry()
    if not registry.pins_ready():
        raise OSError("Frame Control couldn't recover a saved headset key. Restore access to the SSH "
                      "and Frame Control folders, then run setup again.")
    return registry


def paired_headset(configured):
    """(keys, last IPs) already saved for this alias's headset. The keys, [(type, blob)],
    are Frame Control's pin, else what ssh's known_hosts has for the address that setup saved.
    Raises OSError or ValueError if the headset had a key that can't be found or read."""
    registry = setup_registry()
    device = registry.by_alias(FRAME_ALIAS)
    if not device and (why := registry.cant_change()):
        raise OSError(f"{why}. Repair that, then run this again")
    pins = [(kind, blob) for kind, blob, _ in frame_devices.pinned_entries(device["id"])] if device else []
    if pins:
        import frame_discovery
        return pins, frame_discovery.usable_ips(a["last_ip"] for a in device.get("addresses") or [] if a.get("last_ip"))
    # For an entry the user wrote, ssh's own rules apply: it may name another file, or another name for the key.
    keys = known_keys(*split_port(configured)) if configured and managed_block() else []
    if (own := registry.recorded_keys(FRAME_ALIAS)) is not None:  # another computer may have had its address before
        keys = [(kind, blob) for kind, blob in keys if frame_devices.fingerprint(blob) in own]
    if not keys and not device and registry.may_have_had(FRAME_ALIAS):
        raise ValueError(f"Frame Control's list of headsets is damaged or missing ({registry.path}). Open Frame Control, or "
                         "restart it if it's open: it brings back the headsets that ~/.ssh/config has. In Devices, use Check its key "
                         "if it asks for that, or add your headset if it isn't there. Then run this again")
    if not keys and device and frame_devices.identity_established(device):
        raise ValueError("it's missing or damaged. In Frame Control, open Devices and use Check its key")
    return keys, []


def new_to_the_app():
    """Whether Frame Control has never had a headset under this alias."""
    registry = frame_devices.Registry()
    try:
        return not registry.by_alias(FRAME_ALIAS) and not registry.cant_change() and not registry.left_over() and not registry.may_have_had(FRAME_ALIAS)
    except OSError:
        return False


def listed_again():
    """If the headset was removed in Devices, the app lists it again. Only once it's set up: its old address may belong to
    another computer now. -> False if that can't be saved."""
    registry = frame_devices.Registry()
    if FRAME_ALIAS in registry.snapshot().get("dismissed", {}):
        try:
            registry.undismiss(FRAME_ALIAS)
            os.utime(CONFIG)  # an app that's running looks again if this file has changed
        except (OSError, frame_devices.DeviceError):
            return False
    return True


def app_has_key():
    """Whether Frame Control has a key of its own for the alias's headset."""
    device = setup_registry().by_alias(FRAME_ALIAS)
    return bool(device and frame_devices.pinned_entries(device["id"]))


def with_key(host, keys, port=22):
    """The address to use for host if it shows one of the keys, else None. ssh connects to whichever
    of a name's IPs answers first, so if another computer answers at one of them, it's the IP that
    showed the key. That's a hint, not proof: see login_options."""
    import frame_link
    saved = [(kind, frame_devices.fingerprint(blob)) for kind, blob in keys]
    ips = resolved_ips(host)[:4]
    shown_by = [ip for ip, ok in zip(ips, together(lambda ip: frame_link.matches_pinned_key(ip, port, saved), ips)) if ok]
    if not shown_by or any(port_open(ip, port) for ip in ips if ip not in shown_by):
        return shown_by[0] if shown_by else None
    return host


def first_addresses(ports=(22,)):
    """Where a first pairing can start: one address, or several if they may be different headsets.
    Only the devkit service shows that a SteamOS headset is there, and pairing with it needs no
    password. So an address where it answers comes first, frame.local before the advertised ones."""
    headsets = advertised_headsets(False, ports)
    names = named_addresses(False, ports)  # only where the devkit service answers
    hosts = list(dict.fromkeys(host for headset in [names, *headsets] for host, _ in headset))
    devkits = dict(zip(hosts, together(is_devkit, hosts)))
    ips = {host: resolved_ips(host) or [host] for host in hosts}

    def ips_of(headset):
        return [ip for host, _ in headset for ip in ips[host]]

    pairing = [found for headset in headsets if (found := [at for at in headset if devkits[at[0]]])]
    for name in reversed(names):
        same = next((headset for headset in pairing if name in headset or set(ips_of([name])) & set(ips_of(headset))), None)
        if same is None:
            pairing.insert(0, [name])
        else:
            same[:] = [name] + [at for at in same if at != name]

    def surest(headset):
        """Without a name that only leads to a link-local address, if there's another: it may be another headset's."""
        return [at for at in headset if not all(ip.lower().startswith("fe80:") for ip in ips[at[0]])] or headset
    pairing = [surest(headset) for headset in pairing]
    headsets = pairing or [surest(headset) for headset in headsets]
    found = [at for headset in headsets for at in headset]
    several = len(headsets) > 1 and len({ips[host][0] for host, _ in found}) > 1 and \
        not (pairing and set.intersection(*(set(ips[host]) for host, _ in found)))
    # Two headsets can answer to one name: it leads to one, and is announced with the other's IP.
    several = several or any(headset[0][0] not in ips_of(headset[:1]) and apart(ips_of(headset[:1]), ips_of(headset[1:]))
                             for headset in pairing)
    return found if several else found[:1]


def saved_keys(configured):
    """paired_headset, or stop: a key that can't be read isn't the same as having none, which would
    allow a first pairing."""
    try:
        return paired_headset(configured)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        say(f"  - couldn't read the SSH key saved for '{FRAME_ALIAS}': {e}")
        raise SystemExit(KEY_PROBLEM) from e


def find_address(configured=None, ports=None):
    """Look for the Frame without being told where it is. -> (host, port), None, or () if the user has to choose. An already
    paired headset is only accepted elsewhere if it shows the SSH key saved for it."""
    ports = ports or ssh_ports(configured)
    keys, last_ips = saved_keys(configured)

    def last_addresses(paired, ports):
        return [at for found in together(lambda ip: usable(ip, paired, ports), last_ips) for at in found]

    def advertised(paired, ports):
        return [at for headset in advertised_headsets(paired, ports) for at in headset]

    if not keys:
        found = first_addresses(ports)
        if len(found) > 1:
            say(f"  - more than one Frame may be answering: {', '.join(shown(*at) for at in dict.fromkeys(found))}. "
                "Type the address of yours")
            return ()
        return found[0] if found else None
    for look in (advertised, last_addresses, named_addresses):
        found = list(dict.fromkeys(look(True, ports)))
        for at, host in zip(found, together(lambda at: with_key(at[0], keys, at[1]), found)):
            if host:
                return host, at[1]
            say(f"  - {shown(*at)}: not the headset '{FRAME_ALIAS}' is paired with (a different SSH key). "
                "Type this address to set it up anyway")
    return None


def is_configured(host, port, configured):
    return bool(configured) and known_name(host, port) == known_name(*split_port(configured))


def usual_port(host):
    """For a name or address without a port: the one that the alias has, if it leads there. Otherwise the one that ssh
    itself takes for it."""
    before, port = split_port(address_before() or "")
    return port if known_name(before) == known_name(host) else frame_devices.effective_port(host, CONFIG)


def pick_host(arg):
    configured = None if arg else address_before()
    known = arg or configured
    if known:
        try:
            host, port = split_port(known)
            if arg in (host, f"[{host}]"):
                port = usual_port(host)
        except ValueError as e:
            say(f"  - {known}: {e}")
        else:
            if not HOST_RE.fullmatch(host):
                say(f"  - {known!r} isn't a host name or IP address")
                return None
            if reachable(host, port):
                return host, port
            say(f"  - {known}: not resolvable, or ports {port} and {DEVKIT_PORT} closed")
    if arg:
        return None
    return find_address(configured)


def make_ssh_dir():
    # Windows: no mode. Python 3.12.4+ turns 0o700 into an owner-only ACL, which locks
    # the user out if the folder's owner is Administrators; the profile's ACL suffices.
    if os.name == "nt":
        SSH_DIR.mkdir(exist_ok=True)
    else:
        SSH_DIR.mkdir(mode=0o700, exist_ok=True)


def make_key(path, kind, comment):
    if path.exists():
        say(f"    exists: {path}")
        return
    bits = ["-b", "3072"] if kind == "rsa" else []
    subprocess.run(["ssh-keygen", "-q", "-t", kind, *bits, "-N", "", "-C", comment, "-f", str(path)], check=True)
    say(f"    created {path}")


def managed_block():
    """The lines of the alias's block in ~/.ssh/config now, or [] without one, or if it isn't clear where it is."""
    lines = frame_devices.config_lines(frame_devices.read_config(CONFIG))
    try:
        at = frame_devices.find_block(lines, FRAME_ALIAS)
    except frame_devices.BrokenBlock:
        return []
    return lines[at[0]:at[1] + 1] if at else []


def config_block(host, port=22, user=FRAME_USER):
    """Port also for 22: without it, a Port further down in ~/.ssh/config would apply."""
    return [BEGIN, f"Host {FRAME_ALIAS}", f"  HostName {host.replace('%', '%%')}", f"  Port {port}",
            f"  User {user}",
            "  IdentityFile ~/.ssh/id_ed25519_frame", "  IdentityFile ~/.ssh/id_rsa_frame_devkit",
            "  IdentitiesOnly yes", "  ServerAliveInterval 30", "Host *", END]


class config_lock:
    """The lock Frame Control takes to edit ~/.ssh/config (frame_devices.file_lock), so a
    running app and this setup never write over each other's change."""

    def __enter__(self):
        self.fh = open(SSH_DIR / "config.frame-control.lock", "a+")
        try:
            for _ in range(300):
                try:
                    if os.name == "nt":
                        import msvcrt
                        self.fh.seek(0)
                        msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.lockf(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError:
                    time.sleep(0.1)
            return self  # 30 s: go ahead rather than fail the setup
        except BaseException:
            self.fh.close()
            raise

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.lockf(self.fh, fcntl.LOCK_UN)
        except OSError:
            pass
        self.fh.close()
        return False


def write_config(host, port=22, user=FRAME_USER, instead_of=None):
    """instead_of: the managed_block() this setup started from. -> False if the app has saved another
    connection since then, which stays."""
    make_ssh_dir()
    with config_lock():
        return _write_config(host, port, user, instead_of)


def read_to_edit():
    try:
        return frame_devices.read_config(CONFIG, to_edit=True)
    except OSError as e:
        raise SystemExit(f"{e}. Repair that, then run the setup again.") from e


def config_parts(text):
    """Split one validated read into our block and everything that must stay."""
    lines = frame_devices.config_lines(text)
    try:
        at = frame_devices.find_block(lines, FRAME_ALIAS)
    except frame_devices.BrokenBlock as e:
        raise SystemExit(f"{e}. Nothing was changed in it.") from e
    if not at:
        return [], lines
    return lines[at[0]:at[1] + 1], lines[:at[0]] + lines[at[1] + 1:]


def _write_config(host, port, user, instead_of):
    """Replace our managed block and put it first: ssh uses the first value it sees per
    option. The trailing "Host *" returns the rest of the file to global scope."""
    old = read_to_edit()
    current, kept = config_parts(old)
    if instead_of is not None and current != instead_of:
        return is_configured(host, port, configured_host()) and configured_user() == user
    block = config_block(host, port, user)
    tmp = CONFIG.with_name(f"config.frame-control.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(frame_devices.config_bytes(frame_devices.config_text(block + kept, old)))
        if not frame_host.make_private(tmp):
            say("    couldn't make ~/.ssh/config private; if ssh says \"Bad owner or permissions\", "
                "Frame Control repairs it when it next connects")
        # On Windows a running ssh.exe (Frame Control's own, say) keeps the config open
        # and locked, so the swap can fail for a moment; keep trying for a while.
        for attempt in range(60):
            if read_to_edit() != old:  # someone else wrote it meanwhile
                return _write_config(host, port, user, instead_of)
            try:
                os.replace(tmp, CONFIG)
                return True
            except PermissionError:
                if attempt == 0:
                    say("    ~/.ssh/config is in use by another ssh; waiting for it...")
                time.sleep(0.5)
        raise SystemExit("~/.ssh/config stayed locked by another program. Quit Frame Control "
                         "and any ssh windows, then run the setup again.")
    finally:
        tmp.unlink(missing_ok=True)


_run_files = None  # removed when this process ends


def login_options(host, port, keys):
    """ssh's options for whom it may log in to. With a paired headset's keys, only those count, whatever
    ~/.ssh/config says: ssh reads them from a file of this run's own, and makes the host prove that it has the
    private one. A jump host or proxy in the config only changes the route. Without any (an empty list), it's a
    first connection, by ssh's own rules, which save a key that's new to it. None: by those rules too, but only
    to a host it knows. Setup never uses a shared connection, and ssh never takes old keys out of known_hosts for it.
    They go after a command's other options: ssh reads in order, and IgnoreUnknown is only for what follows it."""
    global _run_files
    if not keys:
        return ["-o", "ControlPath=none", "-o", "UpdateHostKeys=no", "-o", f"StrictHostKeyChecking={'yes' if keys is None else 'accept-new'}"]
    _run_files = _run_files or tempfile.TemporaryDirectory(prefix="frame-connect-")
    path = Path(_run_files.name) / "known_hosts"
    lines = [f"{known_name(host, port)} {kind} {blob}" for kind, blob in keys]
    for name in ("known_hosts", "known_hosts2"):  # keys the user has marked as revoked stay so
        with contextlib.suppress(FileNotFoundError):
            lines += [line for line in (SSH_DIR / name).read_text(encoding="utf-8", errors="replace").splitlines() if line.lstrip().startswith("@revoked")]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    options = ["ControlPath=none", "StrictHostKeyChecking=yes", 'UserKnownHostsFile="%s"' % path.as_posix().replace("%", "%%"),
               "GlobalKnownHostsFile=/dev/null", f"HostKeyAlias={known_name(host, port)}", "VerifyHostKeyDNS=no",
               "NoHostAuthenticationForLocalhost=no",
               # Not every ssh has these: they came with OpenSSH 6.8 and 8.5, Apple's ssh, and Debian's and Ubuntu's.
               "IgnoreUnknown=*", "UpdateHostKeys=no", "KnownHostsCommand=none", "NoHostAuthenticationForProxyCommand=no", "GSSAPIKeyExchange=no"]
    return [arg for option in options for arg in ("-o", option)]


def wont_start(options=()):
    """Why ssh wouldn't start for the alias, or None. It stops at an option it doesn't know: one of these, or one in
    ~/.ssh/config."""
    try:
        r = frame_host.run_ssh(["ssh", *options, "-G", FRAME_ALIAS], capture_output=True, stdin=subprocess.DEVNULL,
                               text=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return ((r.stderr or "").strip().splitlines() or [f"exit code {r.returncode}"])[0] if r.returncode else None


def to_host(host):
    """ssh's option to connect to exactly this host, whatever ~/.ssh/config has for its name."""
    return ["-o", f"HostName={host.replace('%', '%%')}"]


def key_login_works(host, port, user, keys=()):
    """Whether `ssh ALIAS` would log in with this address in our block. The block isn't there yet: it's
    only written for an address where a login has worked, since the app reads it as a headset that
    was set up, and saves its key. An earlier one still is, so everything it can set is given here."""
    try:
        return frame_host.run_ssh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                                   *to_host(host), "-o", f"User={user}",
                                   "-o", f"Port={port}", "-o", "IdentitiesOnly=yes",
                                   "-i", str(KEY), "-i", str(DEVKIT_KEY), *login_options(host, port, keys), FRAME_ALIAS, "true"],
                                  capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def configured_user():
    """The User in our managed block, so a re-run keeps one the headset named earlier."""
    for line in managed_block():
        if line.startswith("  User "):
            name = line[7:].strip()
            return name if NAME_RE.fullmatch(name) else None
    return None


def configured_host():
    """Reuse the last configured route (including custom port) before trying .local."""
    host, port = None, None
    for line in managed_block():
        if line.startswith("  HostName "):
            cand = line[11:].strip().replace("%%", "%")
            if HOST_RE.fullmatch(cand):
                host = cand
        elif line.startswith("  Port "):
            cand = line[7:].strip()
            if cand.isascii() and cand.isdigit() and 1 <= int(cand) <= 65535:
                port = int(cand)
    if not host:
        return None
    if not port:  # saved before it always had a Port: ssh may take one from further down
        port = frame_devices.effective_port(FRAME_ALIAS, CONFIG)
    return join_port(host, port)


def hand_written():
    """The address of an entry for the alias that isn't ours, or None. ssh -G answers with the alias itself both for
    an entry without a HostName and for no entry at all. With -v it names the Host entries it used. A Match block
    shows by its address, if a name that nobody uses gets another one."""
    if not CONFIG.exists() and not frame_devices.reads_by_itself(CONFIG):
        return None

    def ask(name):
        r = frame_devices.ask_ssh(CONFIG, "-v", "-G", name)
        values = dict(line.partition(" ")[::2] for line in (r.stdout or "").splitlines())
        # Entries for every name, like "*", aren't about this one.
        named = any(re.search(r"\w", pattern) for pattern in re.findall(r"Applying options for (\S+)", r.stderr or ""))
        return named, values.get("hostname", ""), values.get("port", "")
    nobody = "no-entry-by-this-name"
    try:
        (named, host, port), (_, others, others_port) = ask(FRAME_ALIAS), ask(nobody)
    except (OSError, subprocess.TimeoutExpired):
        return None
    named = named or host.replace(FRAME_ALIAS, "@") != others.replace(nobody, "@") or port != others_port
    return join_port(host, int(port)) if named and HOST_RE.fullmatch(host) and port.isdigit() else None


def address_before():
    """Where the alias leads now, if it's set up."""
    return configured_host() or hand_written()


def pair_with_devkit(host, port, user, keys=()):
    """Try devkit pairing and confirm key login. -> (user, None) or (user, reason to fall back)."""
    say("==> Pairing through the headset's SteamOS devkit service (no password)")
    chosen = [user]

    def use_login(login):
        if login == chosen[0]:
            return
        if USER_FROM_ENV:
            say(f"    the headset logs in as '{login}'; keeping FRAME_USER={user}")
        else:
            chosen[0] = login
            say(f"    the headset logs in as '{login}'")

    try:
        pub = DEVKIT_KEY.with_suffix(".pub").read_text(encoding="utf-8")
    except OSError as e:
        return user, f"can't read the pairing key: {e}"
    reason = devkit_pair(host, pub, key_comment(platform.node()), on_login=use_login)
    if reason:
        return chosen[0], reason
    # The approval is what turns sshd on, so it may take a moment to answer.
    for _ in range(10):
        if key_login_works(host, port, chosen[0], keys):
            return chosen[0], None
        time.sleep(1)
    return chosen[0], "paired, but key login still fails"


def agreed(question):
    """Whether the user says yes. No is the default, and the answer when there's nobody to ask."""
    try:
        return input(question).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def how_to_remove(host, port):
    """Which lines of ~/.ssh/known_hosts the user has to change for an address, the last one first so that the numbers
    stay right. Not `ssh-keygen -R`: it replaces the user's backup and a link, and removes lines that are for others too."""
    name, path = known_name(host, port), SSH_DIR / "known_hosts"
    r = frame_host.run_ssh(["ssh-keygen", "-F", name, "-f", str(path)], capture_output=True, stdin=subprocess.DEVNULL, text=True,
                           encoding="utf-8", errors="replace", timeout=5)
    steps = []
    for text in (r.stdout or "").splitlines():
        if text.startswith("# Host "):
            line = text.rpartition(" line ")[2].split()[0]
        elif text and text[0] not in "#@":
            names = [name] if text[0] == "|" else text.split()[0].lower().split(",")
            steps.insert(0, f"delete line {line}" if names == [name] else
                         f"take '{name}' out of line {line}, which is for other names too" if name in names else
                         f"change line {line}, which is for other names too, so that it no longer matches '{name}'")
    return f"in {path}, {', then '.join(steps)}"


def after_a_reset(address, in_the_app):
    """What helps if the login failed because a reset or reinstalled headset has a new key: where the old one is saved."""
    if in_the_app:
        say("If you reset or reinstalled the Frame, it has a new SSH key: in Frame Control, open Devices and use Check its key. Then run this again.")
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        if known_keys(*address):
            say(f"If you reset or reinstalled the Frame, it has a new SSH key. Remove the old one: {how_to_remove(*address)}. Then run this again.")


def kept_newer(host, port):
    say(f"Frame Control saved another connection for '{FRAME_ALIAS}' while this was running, so that one was kept: "
        f"{configured_user() or FRAME_USER} at {shown(*split_port(configured_host())) if configured_host() else 'no address'}. "
        f"To use {shown(host, port)} instead, run this again with it.")


def send_password(host, port, user, keys):
    """Without pairing: copy the key with the Developer Mode password, after a yes to this address.
    -> whether key login works then, or None if the user said no."""
    if not agreed(f"Send the Developer Mode password to {user} at {shown(host, port)}? Only if that's your Frame [y/N]: "):
        say("Nothing was sent. To use another address, run this again with it.")
        return None
    say("    copying the key: enter the Developer Mode password when asked")
    pub = KEY.with_suffix(".pub").read_text(encoding="utf-8").strip()
    r = subprocess.run(["ssh", "-o", "PubkeyAuthentication=no", *to_host(host), "-p", str(port),
                        *login_options(host, port, keys), f"{user}@{host}", ADD_KEY_CMD],
                       input=pub + "\n", text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0 and key_login_works(host, port, user, keys)


def use_alias(alias):
    """--alias: set up another headset under its own ~/.ssh/config alias (Devices tab)."""
    global FRAME_ALIAS, BEGIN, END
    if not NAME_RE.fullmatch(alias):
        sys.exit(f"--alias must be a plain name, not {alias!r}")
    FRAME_ALIAS = alias
    BEGIN = f"# >>> steam-frame ({FRAME_ALIAS}) >>>"
    END = f"# <<< steam-frame ({FRAME_ALIAS}) <<<"


def use_user(user):
    """--user: FRAME_USER, for a new terminal window that doesn't get the app's environment."""
    global FRAME_USER, USER_FROM_ENV
    if not NAME_RE.fullmatch(user):
        sys.exit(f"--user must be a plain name, not {user!r}")
    FRAME_USER, USER_FROM_ENV = user, True


def main(argv):
    if argv and argv[0] in ("-h", "--help"):
        sys.exit(__doc__)
    while len(argv) >= 2 and argv[0] in ("--alias", "--user"):
        (use_alias if argv[0] == "--alias" else use_user)(argv[1])
        argv = argv[2:]
    try:
        setup_registry()  # even an explicit address must wait for key recovery
    except OSError as exc:
        say(str(exc))
        raise SystemExit(KEY_PROBLEM) from exc
    say("==> Looking for the Steam Frame")
    before, _ = config_parts(read_to_edit())  # before even the first address lookup
    frame_devices.let_ssh_read(CONFIG)
    arg, configured = (argv[0] if argv else None), address_before()
    found = pick_host(arg)
    while not found:
        if found is None:
            say("Could not reach the Frame over SSH.")
            say("Check: headset awake; Developer Mode on and a user password set; same network; no client isolation.")
            if frame_host.MAC:
                say("On macOS, also check System Settings > Privacy & Security > Local Network.")
        try:
            typed = input("Type the Frame's IP address (Quick Settings shows it), or press Enter to quit: ").strip()
        except (EOFError, KeyboardInterrupt):
            typed = ""
        if not typed:
            return 1
        arg = typed
        found = pick_host(typed)
    host, port = found
    keys = saved_keys(configured)[0] if not arg or is_configured(host, port, configured) else []
    in_the_app = bool(keys) and app_has_key()
    if not in_the_app and is_configured(host, port, configured) and frame_devices.Registry().recorded_keys(FRAME_ALIAS) is None:
        keys = []  # what known_hosts has for this address is ssh's own business
    say(f"    found: {host}" + (f" port {port}" if port != 22 else ""))

    say("==> SSH keys")
    make_ssh_dir()
    make_key(KEY, "ed25519", f"{platform.node() or 'computer'}->steam-frame")
    make_key(DEVKIT_KEY, "rsa", key_comment(platform.node()))

    user = FRAME_USER if USER_FROM_ENV else (configured_user() or FRAME_USER)
    say("==> Checking key login")
    if keys and (problem := wont_start(login_options(host, port, keys))):
        say(f"ssh can't check the SSH key saved for '{FRAME_ALIAS}', so nothing was changed: {problem}")
        say("If ssh is an old version, update it. Then run this again.")
        return 1
    try:
        if key_login_works(host, port, user, keys):
            say("    key login already works")
        else:
            user, reason = pair_with_devkit(host, port, user, keys)
            if not reason:
                say("    paired; key login OK")
            else:
                say(f"    {reason}; falling back to the password")
                works = send_password(host, port, user, keys)
                if works is None:
                    return 1
                if not works:
                    say("Key login still isn't working. Check the password and run this again.")
                    after_a_reset(split_port(configured) if keys and configured else (host, port), in_the_app)
                    return 1
                say("    key login OK")
    except KeyboardInterrupt:  # at ssh's password prompt too: cancelling isn't a wrong password
        say("\nStopped. The SSH alias wasn't changed.")
        return 1
    ssh_agrees = remember(host, port, user, keys)
    if not ssh_agrees and not in_the_app:  # the app would go by what known_hosts has for this address
        say(f"The login works, but known_hosts has another key for this address, so nothing was saved. Remove it: "
            f"{how_to_remove(host, port)}. Then run this again.")
        return 1
    # The login went by the key that the app has, or the app takes the one that ssh has saved now.
    sure = in_the_app or new_to_the_app()
    say(f"==> ~/.ssh/config alias '{FRAME_ALIAS}' -> {host}")
    try:
        if not write_config(host, port, user, instead_of=before):
            kept_newer(host, port)
            return 1
    except OSError as e:
        say(f"The login works, but the alias couldn't be saved: {e}. Make {SSH_DIR} writable and run this again.")
        return 1
    reached = "Frame Control can reach the Frame now. " if listed_again() and sure else \
        "If Frame Control still needs something from you before it connects, Devices there says what. "
    if keys and (problem := wont_start()):  # setup's own logins skip an option that ssh doesn't know
        say(f"\nDone. {reached}But `ssh {FRAME_ALIAS}` in a terminal won't start: {problem}")
        return 0
    say(f"\nDone. {reached}" + (
        f"In a terminal: ssh {FRAME_ALIAS}" if ssh_agrees else
        f"For `ssh {FRAME_ALIAS}` in a terminal, first remove the other key that known_hosts has for this address: "
        f"{how_to_remove(host, port)}"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
