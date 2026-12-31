"""Anonymous analytics for Frame Control, sent to PostHog. Python stdlib only.

Three levels, each chosen in the page's Privacy panel (docs/privacy.md lists
every event and property):

- usage (on by default, after the first-run notice has been shown): installs of
  Frame Control, daily opens, updates, which tabs are used, and whether installs
  on the Frame worked, with an error category from a fixed list. Never file
  names, paths, hostnames, IP addresses, window titles or account data.
- compat (opt-in): Android compatibility reports, the same fields the Report
  dialog shows, so they reach the shared database (frame_compat_db.py). The
  maintainer's sync (python3 ui/frame_compat_db.py sync) moves them there.
- diagnostics (opt-in): error messages and Python tracebacks, scrubbed of
  home folders, user names, addresses and keys.

The first-run notice offers compat and diagnostics together, and the page's
Report a problem dialog (frame_report.py) sends bug reports privately to the
same project whatever is chosen here.

Events are identified by a random id made on first run, not by the person or
computer, and sent without person profiles or GeoIP. Opens, installs and updates
carry a country instead, worked out on this computer from its time zone setting
(frame_timezones.py), to see roughly where Frame Control is used. Nothing is sent without a
project key (ui/telemetry.json or $FRAME_CONTROL_POSTHOG_KEY), from a source
checkout unless $FRAME_CONTROL_TELEMETRY=1, or when $DO_NOT_TRACK=1 or
$FRAME_CONTROL_TELEMETRY=0.

Events wait in an outbox file and are sent in batches from a background thread,
so going offline loses nothing. The last SENT_KEEP sent events are kept on this
computer so the page can show exactly what left it.
"""
import contextlib
import http.client
import ipaddress
import json
import os
import platform
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import frame_devices
import frame_host
import frame_timezones

HERE = Path(__file__).resolve().parent
STATE = frame_host.data_dir('telemetry')
SETTINGS = STATE / 'settings.json'
OUTBOX = STATE / 'outbox.jsonl'
SENT = STATE / 'sent.jsonl'
SENT_KEEP = 200
FRAMES_SEEN_KEEP = 100  # build/headset pairs already reported, enough for several headsets' updates
OUTBOX_MAX = 2000  # events kept while offline; the oldest go first
FLUSH_EVERY = 60
REPEAT_WINDOW = 600  # the same diagnostic error is sent at most once in this many seconds
# Not faults in Frame Control: the headset asleep, away or not set up yet, or ssh and the headset
# not trusting each other (a host key that changed, a key not authorised): the page says what to do
# about each (Devices tab, Set Up Connection). The status poll
# meets these every few seconds, so each is sent at most once per session, whatever the wording,
# but only for an error marked where ssh ran as ssh failing to reach the headset
# (frame_host.link_failure). The message alone isn't evidence: a download's "Connection reset by
# peer", or a file name with ssh's words in it, keeps the usual window.
EXPECTED_CATEGORIES = ('frame_unreachable', 'frame_not_set_up', 'frame_auth')
# Expected outcomes still belong in fixed-category usage analytics, but not in error tracking.
NON_EXCEPTION_CATEGORIES = frozenset(('apk_needs_newer_android', 'cancelled', 'desktop_closed',
                                      'flatpak_wrong_arch', 'rdp_client_missing', 'title_needs_steam_app'))
# tool_missing is one of them only when the error names the local tool: a bare "[WinError 2]"
# can just as well be a file missing from Frame Control itself, which is a bug worth seeing.
NAMED_TOOL_MISSING = re.compile(r"No such file or directory: '(?:ssh|scp|rsync|adb)(?:\.exe)?'")
DEFAULT_HOST = 'https://us.i.posthog.com'

LEVELS = ('usage', 'compat', 'diagnostics')
NOTICE_VERSION = 2  # raise when the notice lists something new: it's shown again (2: country)
# Events the page may send through /api/telemetry, and the properties each may carry.
PAGE_EVENTS = {'tab_viewed': {'tab'}, 'update_offered': {'to_version'},
               'update_started': {'to_version'}, 'update_failed': {'to_version', 'error_category'}}
TABS = {'home', 'apps', 'games', 'tools', 'settings', 'capture', 'devices', 'control', 'android'}

_lock = threading.RLock()
_send_lock = threading.Lock()  # held while sending; consent changes wait for it
_seen_errors = {}
_flusher = None
_wake = threading.Event()


# ---- configuration and settings -------------------------------------------------

def config():
    """PostHog host and project key: the environment, else ui/telemetry.json."""
    try:
        with open(HERE / 'telemetry.json', encoding='utf-8') as f:
            c = json.load(f)
        if not isinstance(c, dict):
            c = {}
    except (OSError, ValueError):
        c = {}
    raw_host = os.environ.get('FRAME_CONTROL_POSTHOG_HOST') or c.get('host') or DEFAULT_HOST
    host = raw_host if isinstance(raw_host, str) else DEFAULT_HOST
    raw_key = os.environ.get('FRAME_CONTROL_POSTHOG_KEY') or c.get('key') or ''
    key = raw_key if isinstance(raw_key, str) else ''
    project = os.environ.get('FRAME_CONTROL_POSTHOG_PROJECT') or c.get('project') or ''
    return {'host': host.rstrip('/'), 'key': key, 'project': str(project)}


def blocked():
    """Why nothing may be sent at all, whatever the settings say, or None."""
    if os.environ.get('DO_NOT_TRACK') == '1' or os.environ.get('FRAME_CONTROL_TELEMETRY') == '0':
        return 'turned off by DO_NOT_TRACK or FRAME_CONTROL_TELEMETRY=0'
    if not config()['key']:
        return 'no PostHog project key in this build'
    if not os.environ.get('FRAME_CONTROL_PACKAGED') and os.environ.get('FRAME_CONTROL_TELEMETRY') != '1':
        return 'running from a source checkout (set FRAME_CONTROL_TELEMETRY=1 to send)'
    return None


def _defaults():
    return {'id': str(uuid.uuid4()), 'usage': True, 'compat': False, 'diagnostics': False,
            'notice_shown': False, 'notice_version': 0, 'installed_sent': False, 'last_version': None, 'last_open_day': None,
            'frames_seen': [], 'compat_sent': []}


_held = False  # by _changing()
SHORT_WAIT = 2  # seconds


@contextlib.contextmanager
def _changing(wait=0):
    """While the settings or the outbox are read and then written: nobody else does that, in this process or in another
    copy of the app that shares the folder. Raises OSError if that one has it. Only a choice that somebody is making
    and the note of what was just sent wait for it (SHORT_WAIT), and hold up nothing else meanwhile. Anything else that the
    app saves by itself is left out then."""
    global _held
    give_up = time.monotonic() + wait
    while True:
        with _lock:
            taking = contextlib.nullcontext() if _held else frame_devices.file_lock(STATE / 'telemetry.lock', timeout=-1)
            try:
                taking.__enter__()
            except OSError:
                if time.monotonic() >= give_up:
                    raise
            else:
                before, _held = _held, True
                try:
                    yield
                    return
                finally:
                    _held = before
                    taking.__exit__(None, None, None)
        time.sleep(0.05)


def _why(error):
    """In a message: why _changing() failed."""
    return error.strerror or "another copy of Frame Control is using it"


def _load():
    """-> (settings, what's wrong with their file). If something is, nobody knows what this person chose: every level
    is off until they choose again."""
    s = _defaults()
    # Every version has written all three: if one is missing, or anything but on or off, something has gone wrong.
    saved, problem = frame_host.load_saved(SETTINGS, lambda d: isinstance(d, dict)
                                           and all(isinstance(d.get(level), bool) for level in LEVELS))
    if problem:
        return {**s, **dict.fromkeys(LEVELS, False)}, problem
    if saved is None:
        if _held:
            try:
                OUTBOX.unlink(missing_ok=True)  # from before somebody deleted the settings: nobody knows what was off, and it has the old id
            except OSError:
                try:
                    s['usage'] = not _read_lines(OUTBOX, strict=True)
                except OSError:
                    s['usage'] = False  # state() says that they're still there, and turning it on deletes them first
            _save(s)  # keep the id stable from the first call
            return s, None
        try:
            with _changing():  # another copy of the app may be starting or saving a choice right now
                return _load()
        except OSError as e:
            return {**s, **dict.fromkeys(LEVELS, False)}, _why(e)
    if isinstance(saved.get('id'), str) and saved['id']:
        s['id'] = saved['id']
    for level in LEVELS:
        s[level] = saved[level]
    for key in ('notice_shown', 'installed_sent'):
        if isinstance(saved.get(key), bool):
            s[key] = saved[key]
    nv = saved.get('notice_version')
    if type(nv) is int and nv >= 0:
        s['notice_version'] = nv
    for key in ('last_version', 'last_open_day'):
        if isinstance(saved.get(key), str) or saved.get(key) is None:
            s[key] = saved.get(key)
    for key in ('frames_seen', 'compat_sent'):
        if isinstance(saved.get(key), list):
            s[key] = [item for item in saved[key] if isinstance(item, str)]
    return s, None


def settings():
    with _lock:
        return _load()[0]


def _save(s, asked=False):
    """asked: it's a choice this person is making now, so they hear about it if it can't be saved."""
    tmp = SETTINGS.with_suffix('.tmp')
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(s, indent=1), encoding='utf-8')
        os.replace(tmp, SETTINGS)
    except OSError as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        if asked:
            raise frame_host.CantReplace(f"nothing was changed in {SETTINGS} ({e.strerror or e})") from e


def enabled(level):
    """Whether events of this level are collected: never when sending is blocked, so a
    source checkout or a test run leaves nothing behind."""
    if blocked():
        return False
    return bool(settings().get(level))


def update_settings(changes):
    """Apply the page's choices. Turning a level off drops its unsent events; a send that this process has under way
    finishes first. Turning one on drops what's still waiting from before, or the level stays off."""
    if not isinstance(changes, dict):
        raise ValueError('expected a JSON object')
    choices = {level: bool(changes[level]) for level in LEVELS if level in changes}
    refused = None
    try:
        with _send_lock, _changing(SHORT_WAIT if choices else 0):
            s, problem = _load()
            if problem and not choices:
                return state()  # only a choice may take the file's place
            frame_host.before_saving(SETTINGS, problem)
            on = [level for level in choices if choices[level] and not s[level]]
            if on:
                try:
                    _drop_unwanted({level: level not in on for level in LEVELS})
                except OSError as e:
                    refused = frame_host.CantReplace("This stays off, because older events that are still waiting couldn't "
                                                     f"be deleted from {OUTBOX} ({e.strerror or e}). Try again.")
                    choices = {level: choices[level] for level in choices if level not in on}
                    if not choices:
                        raise refused from e
            if changes.get('noticeShown'):
                s['notice_shown'], s['notice_version'] = True, NOTICE_VERSION
            if choices:
                s.update(choices, notice_shown=True)  # only the notice itself moves notice_version on
            _save(s, asked=True)
            with contextlib.suppress(OSError):  # state() says so, and flush() tries again
                _drop_unwanted(s)
    except OSError as e:
        raise frame_host.CantReplace(f"nothing was changed in {SETTINGS} ({_why(e)}). Try again.") from e
    if choices.get('compat'):
        backfill_compat()
    _wake.set()
    if refused:
        raise refused
    return state()


def _notice_current(s):
    """Whether the notice this person saw lists everything that's sent now. If not, the page
    shows it again, and what it added waits until it has been seen."""
    return s['notice_shown'] and s['notice_version'] >= NOTICE_VERSION


def state():
    """What the page shows: the choices, why sending is blocked, and what was sent. undeleted: some of what's waiting
    belongs to a level that's off, so it's never sent, but it isn't deleted yet. Or nobody knows, as it can't be read."""
    with _lock:
        s, problem = _load()
        try:
            waiting = _read_lines(OUTBOX, strict=True)
            undeleted = not all(_wanted(e, s) for e in waiting)
        except OSError:
            waiting, undeleted = [], not all(s[level] for level in LEVELS)
    return {'problem': problem, 'usage': s['usage'], 'compat': s['compat'], 'noticeShown': _notice_current(s),
            'diagnostics': s['diagnostics'],
            'blocked': blocked(), 'id': s['id'], 'queued': len(waiting),
            'undeleted': undeleted and not problem,
            'sent': list(reversed(_read_lines(SENT)))[:50]}


# ---- scrubbing and error categories ---------------------------------------------

def _user_names():
    names = set()
    for v in (os.environ.get('USER'), os.environ.get('USERNAME'), Path.home().name):
        if v and len(v) > 2:
            names.add(v)
    return names


URL_RE = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*://[^\s\'"<>]+')
SCRUBS = [
    (re.compile(r'ssh-(?:rsa|ed25519|dss)\s+\S+'), '<ssh-key>'),
    (re.compile(r'-----BEGIN [^-]+-----.*?-----END [^-]+-----', re.S), '<pem>'),
    (re.compile(r'\b(?:phc|phx|ghp|gho|ghu|ghs|github_pat|sk|pk|rk|xox[abpr])[_-][A-Za-z0-9_-]{12,}'), '<token>'),
    (re.compile(r'(?i)\b(token|key|secret|password|passwd|pwd|auth|signature|sig)=[^\s&]+'), r'\1=<redacted>'),
    (re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+'), '<email>'),
    (re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b'), '<ip>'),
    (re.compile(r'\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b'), '<mac>'),
    (re.compile(r'\b7656119\d{10}\b'), '<steamid>'),
    (re.compile(r'\b(?:[\w-]+\.)+(?:local|lan|home|internal|localdomain|ts\.net)\b'), '<host>'),
    (re.compile(r'\b[0-9a-fA-F]{32,}\b'), '<hex>'),
]
IPV6_RE = re.compile(r'(?<![\w:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?:%\w+)?(?![\w:])')


def _ipv6(m):
    try:
        ipaddress.IPv6Address(m.group(0).split('%')[0])
        return '<ip>'
    except ValueError:
        return m.group(0)


def public_host(host):
    """A host name that's safe to send: not an address, not a private or single-label name."""
    host = (host or '').lower().rstrip('.')
    if not host or '.' not in host:
        return None
    try:
        ipaddress.ip_address(host.strip('[]'))
        return None
    except ValueError:
        pass
    if re.search(r'\.(?:local|lan|home|internal|localdomain|ts\.net|arpa)$', host) or not re.fullmatch(r'[a-z0-9.-]+', host):
        return None
    return host


def _scrub_url(u):
    """Only the scheme and a public host name of a URL; never user names, passwords, ports,
    paths or queries."""
    try:
        parts = urlsplit(u)
        host = public_host(parts.hostname)
    except ValueError:
        host = None
    return f'{parts.scheme}://{host}/…' if host else '<url>'


def scrub(text, limit=2000, *, _sub=re.sub):
    """Text with URLs, home folders, user names, addresses, hosts, ids and keys replaced."""
    # The internal substitution hook lets the connection log retain source ranges through
    # this exact pipeline. Ordinary callers keep the same substitutions and output limit.
    if text is None:
        return None
    t = _sub(URL_RE, lambda m: _scrub_url(m.group(0)), str(text))  # first, before anything splits a URL
    home = str(Path.home())
    if len(home) > 3:
        t = _sub(re.escape(home), '~', t)
    # A home folder's whole name ("C:\Users\Jane Doe", "/Users/O'Brien"), up to the next separator.
    t = _sub(r'''(?i)(/Users/|/home/|[A-Za-z]:[\\/]+Users[\\/]+)[^\\/\n"]+''', r'\1<user>', t)
    # ssh's "user@host: ..." and "user@host's password:", the whole field: the user even with
    # spaces or a DOMAIN\ prefix, the host even a full domain name. Before the email rule, which
    # would otherwise take only the last word of the user.
    t = _sub(r'''(?m)(?:^|(?<=: )|(?<=\| ))[^@\n:|"<]{1,64}@[\w.\[\]%:<>-]+?(?=:(?:\s|$)|'s\s)''',
               '<user>@<host>', t)
    for pattern, repl in SCRUBS:
        t = _sub(pattern, repl, t)
    t = _sub(r'(?<![\w.+\\<-])[\w.+\\-]+@(?=[A-Za-z\[<])', '<user>@', t)  # any other word@host
    t = _sub(IPV6_RE, _ipv6, t)
    for name in _user_names():
        t = _sub(r'\b%s\b' % re.escape(name), '<user>', t)
    return t[:limit]


INSTALLER_CODES = frozenset((
    'INSTALL_FAILED_INSUFFICIENT_STORAGE', 'INSTALL_FAILED_INVALID_APK', 'INSTALL_FAILED_MISSING_SHARED_LIBRARY',
    'INSTALL_FAILED_NO_MATCHING_ABIS', 'INSTALL_FAILED_OLDER_SDK', 'INSTALL_FAILED_UPDATE_INCOMPATIBLE',
    'INSTALL_FAILED_VERSION_DOWNGRADE', 'INSTALL_FAILED_ALREADY_EXISTS', 'INSTALL_PARSE_FAILED_NO_CERTIFICATES',
    'INSTALL_PARSE_FAILED_BAD_MANIFEST', 'INSTALL_PARSE_FAILED_NOT_APK',
))


# From the most to the least specific; the first match wins.
CATEGORIES = [
    # A web-link download (frame_webinstall) that broke or didn't check out: not the headset,
    # whatever the reason, and first so a file name in the message can't put it elsewhere.
    ('download_failed', re.compile(r"\A(?:download failed: |download cut off at |downloaded \d+ bytes; |"
                                   r"the server says \d+ bytes; )|doesn't match the manifest's sha256; "
                                   r"not installing it\Z")),
    ('title_target_missing', re.compile(r'is not a file in the title\Z')),
    ('title_runtime_unsupported', re.compile(r"isn't a program the Frame can start\Z|can't use .+; choose one of |"
                                             r"which Proton can't run\Z|the Frame runs ARM64 and x86-64 \(through FEX\) only\Z|"
                                             r'\AFrame FEX is unavailable;')),
    ('title_needs_steam_app', re.compile(r"\AUploaded, but Steam didn't register it: .*wants to run as app id "
                                         r"[0-9]+, which is not installed\.?\Z", re.I)),
    ('steam_not_running', re.compile(r"\ASteam's UI isn't answering on .*Connection refused|"
                                     r"\AUploaded, but Steam didn't register it: .*not running")),
    ('steam_not_responding', re.compile(r"\ASteam's UI (?:isn't answering on|returned an unexpected page list)|"
                                        r'\Ano SharedJSContext page; Steam may still be starting|'
                                        r'\A(?:invalid DevTools WebSocket URL|DevTools(?: |:))')),
    ('steam_not_owned', re.compile(r'\AThis paid utility is not owned by the Frame account\.')),
    ('frame_disk_full', re.compile(r"(?i)\ASteam couldn't install .*: (?:not enough (?:free )?disk space|disk full|no space left)")),
    ('steam_install_failed', re.compile(r"\ASteam couldn't install .+: ")),
    ('steam_shortcut', re.compile(r"\A(?:Uploaded, but Steam didn't register it: |Steam registered the title but its shortcut |"
                                   r"steam-client-create-shortcut gave no usable answer:)")),
    ('android_installer', re.compile(r'INSTALL_(?:FAILED|PARSE_FAILED)_[A-Z_]+')),
    ('apk_needs_newer_android', re.compile(r'needs Android API')),
    ('apk_wrong_abi', re.compile(r'no arm64-v8a build')),
    ('flatpak_wrong_arch', re.compile(r'no ARM64 \(aarch64\) Linux build on Flathub')),
    ('layer_missing', re.compile(r'OpenXR compatibility layer')),
    ('apk_repack_failed', re.compile(r'could not prepare the APK for the Frame')),
    ('rdp_client_missing', re.compile(r'No RDP client found: install Remmina or FreeRDP')),
    ('tool_missing', re.compile(r"\[WinError 2\]|No such file or directory: '(?:ssh|scp|rsync|adb)")),
    ('desktop_closed', re.compile(r'plasmashell is not running')),
    ('apk_unreadable', re.compile(r'(?i)not a zip|bad apk|AndroidManifest|ApkError|unexpected package name|'
                                  r'not a readable APK|not an APK|APK manifest|in the APK (?:uses a compression|is )')),
    ('cant_run_on_frame', re.compile(r"can't run on the Frame")),
    ('steam_shortcut', re.compile(r'(?i)steam did not return a shortcut|shortcut list|no Steam shortcut')),
    # The Frame-side scripts that talk to the Steam client's UI (frame/android/steam_shortcuts.py), which
    # fail with their own words or a Python traceback, its last lines kept. Before frame_unreachable:
    # "Connection refused" and "timed out" here are Steam's debug port on the Frame, not ssh.
    ('steam_not_running', re.compile(r'SharedJSContext not found|'
                                     r'URLError: <urlopen error \[Errno 111\] Connection refused>|'
                                     r'ConnectionRefusedError: \[Errno 111\]')),
    ('steam_not_responding', re.compile(r'websocket handshake failed|(?:socket\.timeout|TimeoutError): timed out|'
                                        r'(?:\A|\n)EOFError\Z')),
    ('steam_js_error', re.compile(r'JS error: ')),
    ('artwork_failed', re.compile(r'incomplete artwork render|artwork renderer did not produce|'
                                  r'render is \d+ bytes of|could not prepare artwork|all five Steam artwork slots')),
    # Copying the APK (or its launcher) to the Frame: rsync or scp ran out of time.
    ('copy_timeout', re.compile(r'to the Frame timed out\Z')),
    ('frame_not_set_up', re.compile(r'(?i)Could not resolve hostname|no "?frame"? (?:SSH )?alias')),
    ('frame_auth', re.compile(r'(?i)Permission denied|Host key verification failed|'
                              r'REMOTE HOST IDENTIFICATION HAS CHANGED|host key is known for')),
    # Anything ssh says about its own connection: "ssh: connect to host … port 22: <reason>" (Windows
    # says "Unknown error"), a dropped shared connection (mux_client_…, client_loop), and Windows'
    # "banner exchange: Connection to UNKNOWN port -1" (its ssh can't name a peer whose connect
    # failed late). A silent exit 255 is marked where ssh ran, not classified from these words.
    ('frame_unreachable', re.compile(r'(?i)timed out|Connection (?:refused|reset|closed)|'
                                     r'Connection to \S+ closed by remote host|No route to host|'
                                     r'Network is unreachable|Host is down|asleep|kex_exchange|banner exchange|'
                                     r'ssh: connect to host |mux_client_|client_loop: |'
                                     r'close - IO is still pending on closed socket')),
    ('ssh_crashed', re.compile(r'ssh (?:exited 3221226091|crashed on this computer)')),
    ('frame_disk_full', re.compile(r'(?i)No space left|disk full|ENOSPC|Not enough free space on the Frame')),
    # rsync or scp failed for another reason ("connection unexpectedly closed", or no words at all).
    ('copy_failed', re.compile(r'\Acopying .+ to the Frame failed: ')),
    ('download_failed', re.compile(r'(?i)HTTP (?:Error )?\d{3}|URLError|download|certificate verify failed')),
    ('flatpak', re.compile(r'(?i)flatpak|flathub')),
    ('cancelled', re.compile(r'(?i)cancel|ssh exited 3221225773')),
    ('lepton', re.compile(r'(?i)lepton|podman|instance')),
]


# Python's own errors for a mistake in Frame Control's code, whatever their message says.
BUG_ERRORS = (KeyError, IndexError, TypeError, AttributeError, NameError, AssertionError,
              ZeroDivisionError, RecursionError, UnicodeError, json.JSONDecodeError)


def categorize(message):
    """(category, detail): a fixed category name, plus an Android installer code when there is one.
    message may be the exception itself: one of BUG_ERRORS is internal_error."""
    if isinstance(message, BUG_ERRORS):
        return 'internal_error', None
    steam_error = getattr(message, 'steam_error', None)
    if steam_error in ('steam_js_error', 'steam_not_responding'):
        return steam_error, None
    text = str(message or '')
    for name, pattern in CATEGORIES:
        m = pattern.search(text)
        if m:
            return name, (m.group(0) if name == 'android_installer' else None)
    if link_failed(message):
        return 'frame_unreachable', None
    return 'other', None


# ---- capturing ------------------------------------------------------------------

def common():
    return {'app_version': app_version(), 'os': frame_host.NAME, 'arch': platform.machine().lower(),
            'python': '%d.%d' % sys.version_info[:2], '$lib': 'frame-control',
            # Anonymous events: no person profile, no location lookup, and a placeholder address,
            # since PostHog stores the sender's IP unless an event gives one.
            '$process_person_profile': False, '$geoip_disable': True, '$ip': '0.0.0.0'}


def app_version():
    v = os.environ.get('FRAME_CONTROL_VERSION')
    if v:
        return v
    try:
        with open(HERE.parent / 'app' / 'package.json', encoding='utf-8') as f:
            data = json.load(f)
        ver = data.get('version') if isinstance(data, dict) else None
        return ver if isinstance(ver, str) and ver else 'dev'
    except (OSError, ValueError):
        return 'dev'


def capture(event, props=None, level='usage'):
    """Queue an event if its level is on. Never raises."""
    return _queue(event, lambda s, waiting: [props or {}], level)


def _queue(event, several, level, wait=0):
    """One event for each of the properties that several(settings, what's waiting) gives, all in one write. Never raises."""
    try:
        if level not in LEVELS or blocked():
            return False
        with _changing(wait):
            s = settings()
            if not s[level]:
                return False
            waiting = _read_lines(OUTBOX, strict=True)
            new = [{'event': event, 'distinct_id': s['id'], 'uuid': str(uuid.uuid4()),
                    'timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                    'properties': {**common(), **props, 'level': level}} for props in several(s, waiting)]
            if new:
                _write_lines(OUTBOX, (waiting + new)[-OUTBOX_MAX:])
        return True
    except Exception:
        return False


def page_event(body):
    """An event from the page, checked against PAGE_EVENTS."""
    if not isinstance(body, dict):
        raise ValueError('expected a JSON object')
    name = body.get('event')
    allowed = PAGE_EVENTS.get(name) if isinstance(name, str) else None
    if allowed is None:
        raise ValueError('unknown event')
    raw_props = body.get('properties')
    if raw_props is not None and not isinstance(raw_props, dict):
        raise ValueError('invalid properties')
    props = {k: str(v)[:40] for k, v in (raw_props or {}).items() if k in allowed}
    if name == 'tab_viewed' and props.get('tab') not in TABS:
        raise ValueError('unknown tab')
    return {'queued': capture(name, props)}


def country():
    """The two-letter country of the computer's time zone setting, or None. Only names in the
    tz database's table count, so nothing else in the setting can be sent. The app passes the
    zone from Electron, which knows it on every OS; from a checkout it's read from /etc/localtime."""
    tz = os.environ.get('FRAME_CONTROL_TIMEZONE') or os.environ.get('TZ', '').lstrip(':')
    if not tz:
        try:
            tz = os.path.realpath('/etc/localtime').split('/zoneinfo/', 1)[1]
        except (OSError, IndexError):
            return None
    return frame_timezones.COUNTRY.get(tz)


def app_started():
    """Once per server start: first install, an update, and one open a day, with the country
    (left out when sending if the notice this person saw came before it: flush)."""
    if blocked():
        return
    with _changing():
        s, problem = _load()
        if problem:
            return
        version, today = app_version(), time.strftime('%Y-%m-%d')
        cc = country()
        where = {'country': cc} if cc else {}
        if not s['installed_sent']:
            capture('app_installed', where)
            s['installed_sent'] = True
        elif s['last_version'] and s['last_version'] != version:
            capture('app_updated', {'from_version': s['last_version'], **where})
        if s['last_open_day'] != today:
            capture('app_opened', where)
            s['last_open_day'] = today
        s['last_version'] = version
        _save(s)


def frame_seen(build, version, headset=None, saved=None):
    """The Frame's SteamOS build (public build numbers), once per build for each headset.
    headset: the anonymous hash from frame_status.headset_id; saved: how many headsets
    this copy of the app has set up."""
    if build:
        _update_health().note_connected()
    headset = headset if isinstance(headset, str) and re.fullmatch(r'[0-9a-f]{16}', headset) else None
    key = f'{build}/{version}' + (f'/{headset}' if headset else '')
    with _lock:
        s, problem = _load()
        if not build or problem or key in s['frames_seen']:
            return  # as nearly always
    try:
        with _changing():  # the choices are read again here, so one that was just made stays
            s, problem = _load()
            if problem or not build or key in s['frames_seen']:
                return
            s['frames_seen'] = (s['frames_seen'] + [key])[-FRAMES_SEEN_KEEP:]
            _save(s)
            p = {'steamos_build': str(build)[:40], 'steamos_version': str(version or '')[:40]}
            if headset:
                p['headset_id'] = headset
            if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 0:
                p['headsets_saved'] = saved
            capture('frame_connected', p)
    except OSError:
        return  # the next status brings it again


def install_finished(kind, ok, seconds=None, error=None, diagnose=True, **props):
    """kind: apk, flatpak, steam, title or web. props must already be public (no file names).
    diagnose=False when the error is reported as a diagnostic elsewhere."""
    if kind == 'title':
        presence = props.get('has_steam_appid_txt')
        runtime = props.get('runtime')
        props = {'has_steam_appid_txt': presence} if isinstance(presence, bool) else {}
        if ok and runtime in ('proton-experimental', 'proton-stable', 'SteamLinuxRuntime_4-arm64', 'SteamLinuxRuntime_4'):
            props['runtime'] = runtime
    elif kind == 'steam' and not ok:
        props = {}
    elif kind == 'web':
        props = {key: props[key] for key, choices in (('stage', ('download', 'install')), ('kind_detail', ('apk', 'title')))
                 if props.get(key) in choices}
    p = {'kind': kind, 'ok': bool(ok), **{k: v for k, v in props.items() if v is not None}}
    if seconds is not None:
        p['seconds'] = round(seconds, 1)
    if error is not None:
        p['error_category'], code = categorize(error)
        if kind == 'apk' and code in INSTALLER_CODES:
            p['installer_code'] = code
    elif not ok:
        p['error_category'] = 'other'
    category = p.get('error_category')
    _update_health().note_install(ok, category in NON_EXCEPTION_CATEGORIES or category in EXPECTED_CATEGORIES)
    capture('install_finished', p)
    if error is not None and not ok and diagnose:
        diagnostic(f'{kind} install failed', error)


def link_failed(error):
    """Whether an ssh helper marked this error (frame_host.link_failure) as ssh failing to reach the
    headset: the error itself, or one it was re-raised from (`raise Failure(...) from e`)."""
    for _ in range(10):  # a cause chain is short; never loop on a cycle
        if error is None:
            return False
        if getattr(error, 'frame_link_failed', False):
            return True
        error = getattr(error, '__cause__', None)
    return False


def diagnostic(where, error, tb=None):
    """An error for the opt-in diagnostics level: scrubbed text, and a traceback if there is one."""
    if not enabled('diagnostics'):
        return
    category = categorize(error)[0]
    if category in NON_EXCEPTION_CATEGORIES or (category == 'tool_missing'
                                                 and NAMED_TOOL_MISSING.search(str(error or ''))):
        return
    if where == 'POST /api/steam install':
        where = 'steam install failed'
    message = scrub(error)
    now = time.time()
    with _lock:
        if category in EXPECTED_CATEGORIES and link_failed(error):
            fingerprint = f'expected|{category}'
            if fingerprint in _seen_errors:
                return
        else:
            fingerprint = f'{where}|{category}|{message[:120]}'
            if now - _seen_errors.get(fingerprint, 0) < REPEAT_WINDOW:
                return
        if len(_seen_errors) > 512:
            for k in [k for k, ts in _seen_errors.items()
                      if not k.startswith('expected|') and now - ts >= REPEAT_WINDOW]:
                _seen_errors.pop(k, None)
        _seen_errors[fingerprint] = now
    exc_type = type(error).__name__ if isinstance(error, BaseException) else 'Error'
    if where in ('title install failed', 'steam install failed', 'web install failed', 'web install', 'apk install failed'):
        message = category
    frames = []
    if tb is None and isinstance(error, BaseException):
        tb = error.__traceback__
    for fs in traceback.extract_tb(tb) if tb else []:
        frames.append({'filename': os.path.basename(fs.filename), 'lineno': fs.lineno, 'function': fs.name,
                       'in_app': True, 'platform': 'python'})
    capture('$exception', {'$exception_list': [{'type': exc_type, 'value': message,
                                                'mechanism': {'handled': True, 'type': 'generic'},
                                                'stacktrace': {'type': 'raw', 'frames': frames[-30:]}}],
                           '$exception_type': exc_type, '$exception_message': message,
                           'where': scrub(where, 200), 'error_category': category},
            level='diagnostics')


COMPAT_FIELDS = ('package', 'version', 'result', 'rating', 'notes', 'via', 'date', 'steamos', 'lepton',
                 'runtime', 'label', 'source', 'id')


def compat_report(report):
    """A compatibility report for the shared database (compat level only). Free text is
    scrubbed; the source is kept only as F-Droid or a public download host."""
    if not isinstance(report, dict) or not report.get('id') or not enabled('compat'):
        return False
    return capture('compat_report', _compat_props(report), level='compat')


def _compat_props(report):
    p = {k: report.get(k) for k in COMPAT_FIELDS if report.get(k) not in (None, '')}
    for k, n in (('notes', 1000), ('label', 120), ('version', 80)):
        if k in p:
            p[k] = scrub(p[k], n)
    src = str(p.pop('source', '') or '')
    if src in ('F-Droid', 'meta-store'):  # fixed source tags, never a person's file name
        p['source'] = src
    elif src.startswith(('http://', 'https://')) and _scrub_url(src) != '<url>':
        p['source'] = _scrub_url(src)
    return p


def backfill_compat():
    """On opting in, share the reports this computer kept before (not ones already sent or queued)."""
    try:
        import frame_compat_db
        if frame_compat_db.shared():
            return  # the maintainer's copy writes to the database directly
        kept = [_compat_props(r) for r in frame_compat_db._outbox() if r.get('id')]
    except Exception:
        return

    def missing(s, waiting):
        done = {*s['compat_sent'], *(e['properties'].get('id') for e in waiting
                                     if e.get('event') == 'compat_report' and isinstance(e.get('properties'), dict))}
        return [p for p in kept if p['id'] not in done]
    if kept:
        _queue('compat_report', missing, 'compat', SHORT_WAIT)


# ---- the outbox -----------------------------------------------------------------

def _read_lines(path, strict=False):
    """strict: raises OSError if there is a file that can't be read, which isn't the same as an empty one."""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            out = []
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
            return out
    except OSError as e:
        if strict and (not isinstance(e, FileNotFoundError) or os.path.lexists(path)):
            raise
        return []


def _write_lines(path, rows):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + '.tmp')
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + '\n' for r in rows)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _wanted(event, s):
    """Whether its level is on."""
    level = event['properties'].get('level') if isinstance(event.get('properties'), dict) else None
    return level in LEVELS and s[level]


def _drop_unwanted(s):
    """Unsent events whose level is now off never leave the computer. -> the others"""
    rows = _read_lines(OUTBOX, strict=True)
    kept = [e for e in rows if _wanted(e, s)]
    if len(kept) != len(rows):
        _write_lines(OUTBOX, kept)
    return kept


def post(batch, timeout=20):
    """Send events to PostHog now. Raises SendError if they weren't accepted."""
    cfg = config()
    if not cfg['key']:
        raise SendError('no PostHog project key in this build')
    for e in batch:  # also events queued by versions that didn't add the placeholder address
        if not isinstance(e.get('properties'), dict):
            e['properties'] = {}
        e['properties']['$ip'] = '0.0.0.0'
    body = json.dumps({'api_key': cfg['key'], 'batch': batch}).encode()
    req = urllib.request.Request(cfg['host'] + '/batch/', data=body, method='POST',
                                 headers={'content-type': 'application/json',
                                          'user-agent': f'FrameControl/{app_version()}'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
    except urllib.error.HTTPError as e:
        e.close()
        raise SendError(f'PostHog said HTTP {e.code}')
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise SendError(f"couldn't reach PostHog: {e}")


def record_sent(events):
    """Add events sent outside the outbox to the log the page shows."""
    with _lock:
        _write_lines(SENT, (_read_lines(SENT) + list(events))[-SENT_KEEP:])


class SendError(RuntimeError):
    pass


def flush(timeout=20):
    """Send what's queued. Returns how many were sent; on failure they stay queued."""
    with _send_lock:
        if blocked():
            return 0
        try:
            with _changing():
                s, problem = _load()
                if problem or not s['notice_shown']:
                    return 0  # with a problem, what's waiting stays until it's known what this person chose
                batch = _drop_unwanted(s)[:100]
        except OSError:
            return 0
        if not batch:
            return 0
        if not _notice_current(s):  # what a newer notice added stays here until it's been seen
            for e in batch:
                if isinstance(e.get('properties'), dict):
                    e['properties'].pop('country', None)
        try:
            post(batch, timeout)
        except SendError:
            return 0
        sent_ids = {e.get('uuid') for e in batch if isinstance(e.get('uuid'), str)}
        with _changing(SHORT_WAIT):  # or it would be sent again, and be missing from what the page lists as sent
            _write_lines(OUTBOX, [e for e in _read_lines(OUTBOX, strict=True)
                                  if not (isinstance(e.get('uuid'), str) and e.get('uuid') in sent_ids)])
            _write_lines(SENT, (_read_lines(SENT) + batch)[-SENT_KEEP:])
            compat = [e['properties'].get('id') for e in batch
                      if e.get('event') == 'compat_report' and isinstance(e.get('properties'), dict)
                      and isinstance(e['properties'].get('id'), str)]
            if compat:  # remembered only once PostHog has them, so an opt-out before sending can't lose them
                s, problem = _load()
                s['compat_sent'] = (s['compat_sent'] + compat)[-5000:]
                if not problem:
                    _save(s)
        return len(batch)


def _update_health():
    import frame_update_health  # it imports this module
    return frame_update_health


def _health_tick():
    try:
        _update_health().tick()
    except Exception:
        pass


def start():
    """Record this start and send in the background from now on."""
    global _flusher
    try:
        app_started()
    except Exception:
        pass
    _health_tick()
    with _lock:
        if _flusher:
            return

        def loop():
            while True:
                _health_tick()
                try:
                    while flush() == 100:  # a full batch: there may be more
                        pass
                except Exception:
                    pass
                _wake.wait(FLUSH_EVERY)
                _wake.clear()

        thread = threading.Thread(target=loop, name='telemetry', daemon=True)
        thread.start()
        _flusher = thread


def wake():
    _wake.set()
