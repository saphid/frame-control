"""The Frame Control case queue: one schema and one private store for every input source.

Every intake source (in-app error reports, the website feedback form, Discord, GitHub
issues, outside PRs, X) becomes a Case. Triage (automation/intake_triage.py) decides
what each case needs; this module only holds the schema, the store, the route map and
the guard that keeps private text out of anything written to GitHub.

The store holds private report text, so it lives on lxso2 under
~/.local/state/frame-control-cases/ (0700 directory, 0600 database), never in the repo.
"""
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path

REPO = 'saphid/frame-control'
OWNER = 'saphid'
STATE_DIR = Path.home() / '.local/state/frame-control-cases'

SOURCES = ('posthog', 'app-feedback', 'feedback-form', 'discord', 'github-issue', 'github-pr', 'x')
KINDS = ('bug', 'idea', 'question', 'security', 'noise')
SEVERITIES = ('low', 'medium', 'high', 'critical')
# public: the text is already public on GitHub. private: it came from a private channel and
# may only reach GitHub as a model-written, guard-checked summary.
PRIVACY = ('public', 'private')
STATUSES = (
    'new',               # waiting for triage
    'needs-info',        # evidence is missing; an ask-for-info draft went to the PM
    'duplicate',         # merged into another case or an existing issue
    'fixed-in-release',  # a published release already contains the fix
    'fixed-on-main',     # merged on main, not released yet
    'actionable',        # confirmed bug or idea; output planned
    'published',         # the public issue exists and carries its labels
    'pm-review',         # ideas below the publish bar, questions, security, outside PRs
    'held',              # output blocked: issue cap or privacy guard; the PM decides
    'closed',            # noise or out of scope
)
OPEN_STATUSES = ('new', 'needs-info', 'actionable', 'published', 'pm-review', 'held')

# Route map: area -> label and the paths it owns. The fix lane reads the label; risky
# routes need Alex's yes before a fix lands (enforced by the consumer, not here).
ROUTES = {
    'ui': ('route:ui', False, ('ui/', 'mac/', 'desktop/'), 'desktop app screens, server, transfers, capture, input'),
    'updater': ('route:updater', True, ('app/updater.js', 'ui/frame_update'), 'app self-update and update checks'),
    'release': ('route:release', True, ('scripts/release', 'scripts/publish-release', 'docs/releases/',
                                       '.github/workflows/release'), 'release builds, installers, publishing'),
    'automation': ('route:automation', True, ('automation/', '.github/'), 'bots, intake, CI and gate workflows'),
    'telemetry': ('route:telemetry', True, ('ui/frame_telemetry.py', 'ui/frame_report.py', 'ui/telemetry.json'),
                  'error reporting, analytics, Report a problem'),
    'electron': ('route:electron', False, ('app/',), 'Electron shell: windows, preferences, login item, OBS source'),
    'headset': ('route:headset', False, ('frame/', 'apk-catalog/', 'compat-db/'),
                'software that runs on the headset: Android apps, Decky, NxNative, compatibility data'),
    'mobile': ('route:mobile', False, ('ios/', 'android/'), 'iPhone and Android companion apps'),
    'site': ('route:site', False, ('site/',), 'framecontrol.fun website and feedback form'),
    'docs': ('route:docs', False, ('docs/', 'README.md'), 'guides and documentation'),
}
AGENT_FIX = 'agent:fix'
TRIAGE_LABELS = {
    AGENT_FIX: ('0e8a16', 'Triage confirmed it; the fix lane may pick it up'),
    **{label: ('c5def5', f'Route: {desc}') for label, _, _, desc in ROUTES.values()},
}


def route_for_paths(paths):
    """The area whose prefix matches most changed paths (longest prefix wins per path)."""
    votes = {}
    for p in paths:
        best = max(((len(pre), area) for area, (_, _, prefixes, _) in ROUTES.items()
                    for pre in prefixes if p.startswith(pre)), default=None)
        if best:
            votes[best[1]] = votes.get(best[1], 0) + 1
    return max(sorted(votes), key=votes.get) if votes else None


def case_id(source, source_id):
    """Stable, non-reversible id: shows nothing about the source item."""
    return 'c-' + hashlib.sha256(f'{source}\0{source_id}'.encode()).hexdigest()[:10]


def content_hash(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


VERSION = re.compile(r'(?<![\d.])v?(\d{1,2}\.\d{1,3}\.\d{1,3})(?!\d|\.\d)')
PLATFORMS = (('Windows', r'\bwin(?:dows|10|11)?\b'), ('macOS', r'\bmac ?os\b|\bmacbook\b|\bmac\b|\bosx\b'),
             ('Linux', r'\blinux\b|\bubuntu\b|\bfedora\b|\barch\b|\bmint\b'), ('iOS', r'\biphone\b|\bios\b'),
             ('Android', r'\bandroid phone\b|\bandroid app\b'), ('SteamOS', r'\bsteam ?os\b|\bsteam deck\b'))


APP_MAJORS = (0, 1)   # Frame Control is 0.x; macOS, Node, SteamOS, Electron... are not
APP_NAME = r'(?:frame[ -]?control|\bfc\b)'
# Words that may stand right before a bare version number of Frame Control.
NEUTRAL = {'on', 'is', 'am', 'using', 'running', 'with', 'version', 'ver', 'v', 'app', 'release', 'at'}
LABEL_WORDS = {'version', 'ver', 'v', 'app', 'release', 'the', 'my', 'current', 'latest', 'newest'}
PREPS = {'on', 'is', 'am', 'using', 'running', 'with', 'at', 'im', "i'm"}
# What may come before "version N" when the version is ours: nothing, or a joining word.
JOINERS = {'and', 'but', 'or', 'now', 'still', 'also', 'currently', 'installed', 'downloaded', 'got', 'have'}
ADVERBS = {'still', 'now', 'currently', 'also', 'just', 'stuck', 'and', 'but', 'keeps', 'kept', 'always', 'often',
           'sometimes', 'randomly', 'constantly'}
SELF_WORDS = {'i', 'we', 'im', "i'm", 'the', 'my', 'a', 'an', 'fc', 'app'}
VERBS = {'crash', 'crashes', 'crashed', 'crashing', 'fail', 'fails', 'failed', 'failing', 'stall', 'stalls',
         'stalled', 'breaks', 'broke', 'broken', 'freezes', 'froze', 'frozen', 'hangs', 'hung', 'works', 'worked',
         'working', 'happens', 'happened', 'disconnects', 'disconnected', 'loops', 'errors'}
# Lower-case subjects that are never Frame Control ("headset firmware on 1.0.3").
OTHER_OWNERS = {'firmware', 'driver', 'drivers', 'runtime', 'kernel', 'beta', 'bios', 'os', 'sdk', 'api', 'plugin',
                'mod', 'game', 'client', 'proton', 'mesa', 'link', 'headset', 'steam', 'steamvr', 'python', 'node',
                'electron', 'chrome', 'obs', 'windows', 'macos', 'linux', 'ios', 'android', 'steamos', 'alvr',
                'wivrn', 'quest', 'openxr', 'vulkan', 'gpu', 'nvidia', 'amd', 'intel', 'controller', 'browser'}


def _clause_words(text):
    """Words of a clause, with "Frame Control" folded into one app word ("FC"): a bare "frame"
    is the Steam Frame headset, not the app."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9']*", text)
    out = []
    for w in words:
        if out and out[-1].lower() == 'frame' and w.lower() == 'control':
            out[-1] = 'FC'
        else:
            out.append(w)
    return out


def _names_a_product(words):
    """Whether a clause names a product other than Frame Control: a mixed-case name (SteamVR,
    WiVRn), a known other owner, or a capitalised word that does not start the clause."""
    for i, w in enumerate(words):
        if w in ('I', 'FC'):
            continue
        if any(ch.isupper() for ch in w[1:]) or w.lower() in OTHER_OWNERS or (w[0].isupper() and i > 0):
            return True
    return False


def _ours(text, m):
    """Whether a bare 0.x/1.x number looks like Frame Control's. A miss is fine; another
    product's version is not. It must follow a neutral word on its own line (never a number
    alone on a line, never a table cell). "<X> version N" is ours only when X is nothing or a
    joining word ("protocol version 1.0.2" is not). "<subject> on/is N" is ours only when the
    clause names no other product and the subject is made of allowlisted words: the reporter,
    the app's own name, articles and one failure verb. Nothing after it may name another
    product ("1.0.2 of ALVR")."""
    line = text[text.rfind('\n', 0, m.start()) + 1:m.start()]
    parts = re.split(r'[.!?;]\s|\(', line)   # not at commas: "SteamVR, version 1.2.3" is SteamVR's
    clause = parts[-1]
    if '|' in clause:
        return False
    if len(parts) > 1 and line.rstrip().rfind('(') > -1 and line.rfind('(') > max(line.rfind('. '), line.rfind('; ')):
        # A bracket right after a product is that product's: "Steam Link (version 1.3.9)".
        before = _clause_words(line[:line.rfind('(')])[-3:]
        if before and _names_a_product(before):
            return False
    words = _clause_words(clause)
    if not words or words[-1].lower() not in NEUTRAL:
        return False
    while words and words[-1].lower() in LABEL_WORDS:
        words.pop()
    if words and words[-1].lower() in PREPS:
        if _names_a_product(words):
            return False   # "On Steam Link the stream crashes on 1.3.9", "With WiVRn my streaming fails"
        while words and words[-1].lower() in PREPS | ADVERBS:
            words.pop()
        if words and words[-1].lower() in LABEL_WORDS - {'the', 'my'}:
            # "<X> version is N", "<X> app on N": X owns it, so X must be nothing or a joining word.
            while words and words[-1].lower() in LABEL_WORDS:
                words.pop()
            if words and words[-1].lower() not in JOINERS:
                return False
        else:
            # Allowlist only: the reporter, the app's own name, an article, and at most one
            # failure verb. "Crashes on 0.4.9", "I am on 0.9.2", "the app is on 0.5.0",
            # "Frame Control app crashes on 0.5.0". Anything else ("upload stalls", "my virtual
            # desktop", "Steam Frame update") is a miss, never another product's version.
            if words and words[-1].lower() in VERBS:
                words.pop()
                while words and words[-1].lower() in ADVERBS:
                    words.pop()
            if any(w.lower() not in SELF_WORDS for w in words):
                return False
    elif words and words[-1].lower() not in JOINERS:
        return False
    after = re.match(r'\s+(?:of|for|in|from)\s+(?:the\s+)?([A-Za-z][\w.-]*)', text[m.end():])
    # "1.0.2 of ALVR", "version 1.0.4 of steamvr": the version belongs to what follows.
    return not (after and (after.group(1)[0].isupper() or after.group(1).lower() in OTHER_OWNERS))


def extract_version(text):
    """The Frame Control version a report names, or ''. A wrong version is worse than none:
    it hides the releases the reporter is missing from the already-fixed check.

    In order: a number labelled "Frame Control" (or "frame-control", "FC"), optionally with
    "app"/"version" between; "updated [Frame Control|the app] [from X] to Y"; then a bare
    0.x/1.x number that passes the ownership check in `_ours`."""
    text = text or ''
    m = re.search(APP_NAME + r'\W{0,4}(?:app\W{0,3})?(?:version\W{0,3})?(?:is\W{1,3})?(?:now\W{1,3})?(?:on\W{1,3})?'
                  + VERSION.pattern,
                  text, re.I)
    if m:
        return m.group(1)
    m = re.search(r'\b(?:updat|upgrad)\w*\s+(?:(?:' + APP_NAME + r'|the app)\s+)?(?:from\s+v?[\d.]+\s+)?to\s+'
                  + VERSION.pattern, text, re.I)
    if m:
        return m.group(1)
    for m in VERSION.finditer(text):
        if version_key(m.group(1))[:1] in [(v,) for v in APP_MAJORS] and _ours(text, m):
            return m.group(1)
    return ''


def extract_platform(text):
    low = (text or '').lower()
    for name, pattern in PLATFORMS:
        if re.search(pattern, low):
            return name
    return ''


def version_key(v):
    try:
        return tuple(int(x) for x in str(v).lstrip('v').split('-')[0].split('+')[0].split('.'))
    except ValueError:
        return ()


# ---------------------------------------------------------------- privacy guard
EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
HANDLE = re.compile(r'(?<![\w`])@[A-Za-z0-9_][A-Za-z0-9_.-]{1,38}')
URL = re.compile(r'https?://[^\s)>\]]+', re.I)
ALLOWED_URL = re.compile(r'https://(?:github\.com/saphid/frame-control(?:[/#?][^\s]*)?|(?:www\.)?framecontrol\.fun(?:/[^\s]*)?)$')
IPV4 = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')
IPV6 = re.compile(r'\b(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}\b', re.I)
PHONE = re.compile(r'(?<!\w)\+?\d[\d ()-]{8,}\d(?!\w)')
HOME_PATH = re.compile(r'(?:/home/|/Users/|[A-Za-z]:\\\\?Users\\\\?)[^/\\\s]+', re.I)
MATRIX_OR_DISCORD = re.compile(r'(?:<@!?\d{15,}>|@[a-z0-9._=-]+:[a-z0-9.-]+|\b\d{17,20}\b)', re.I)
STREET = re.compile(r'\b\d{1,5}\s+(?:[A-Z][a-z]+\s){1,3}(?:St|Street|Rd|Road|Ave|Avenue|Lane|Ln|Drive|Dr|Blvd|Way|Court|Ct)\b')
COORDS = re.compile(r'-?\d{1,3}\.\d{3,},\s*-?\d{1,3}\.\d{3,}')
MAC_ADDR = re.compile(r'\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b', re.I)
SERIAL = re.compile(r'\b(?:serial|s/n|device id|headset_id)\s*[:=#]?\s*[A-Za-z0-9-]{6,}', re.I)
SHINGLE = 8


def _words(text):
    return re.findall(r"[a-z0-9']+", (text or '').lower())


def shingles(text, n=SHINGLE):
    w = _words(text)
    return {' '.join(w[i:i + n]) for i in range(len(w) - n + 1)}


def pii_problems(text, identities=(), private_texts=()):
    """Reasons `text` must not be written to GitHub. Empty list means it passed.

    identities: names, handles and account names known from the sources (matched as words).
    private_texts: the private report texts the output was derived from; an 8-word run copied
    from any of them counts as verbatim private text.
    """
    text = text or ''
    found = []
    checks = (('email address', EMAIL), ('@handle', HANDLE), ('IP address', IPV4), ('IP address', IPV6),
              ('phone number', PHONE), ('home path with account name', HOME_PATH),
              ('chat account id', MATRIX_OR_DISCORD), ('street address', STREET), ('coordinates', COORDS),
              ('hardware address', MAC_ADDR), ('device identifier', SERIAL))
    for reason, pattern in checks:
        if pattern.search(text):
            found.append(reason)
    for url in URL.findall(text):
        if not ALLOWED_URL.match(url.rstrip('.,;:')):
            found.append('link outside the public repo and site')
            break
    low = text.lower()
    for ident in identities:
        ident = (ident or '').strip().lstrip('@')
        if len(ident) >= 3 and re.search(r'(?<![a-z0-9])' + re.escape(ident.lower()) + r'(?![a-z0-9])', low):
            found.append('known name or handle')
            break
    out = shingles(text)
    if out and any(out & shingles(p) for p in private_texts if p):
        found.append('verbatim private text')
    return sorted(set(found))


# ---------------------------------------------------------------- store
SCHEMA = """
CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL, privacy TEXT NOT NULL,
  kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new', title TEXT NOT NULL DEFAULT '',
  public_title TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', repro TEXT NOT NULL DEFAULT '[]',
  area TEXT NOT NULL DEFAULT '', app_version TEXT NOT NULL DEFAULT '', platform TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '', severity TEXT NOT NULL DEFAULT '', dedupe_key TEXT NOT NULL,
  reporters INTEGER NOT NULL DEFAULT 1, links TEXT NOT NULL DEFAULT '[]', extra TEXT NOT NULL DEFAULT '{}',
  content_hash TEXT NOT NULL, triaged_hash TEXT NOT NULL DEFAULT '', parent TEXT NOT NULL DEFAULT '',
  issue INTEGER, fixed_by TEXT NOT NULL DEFAULT '[]', draft TEXT NOT NULL DEFAULT '',
  reported_hash TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '', approved INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  first_seen INTEGER NOT NULL, updated INTEGER NOT NULL, UNIQUE(source, source_id));
CREATE INDEX IF NOT EXISTS cases_dedupe ON cases(dedupe_key);
CREATE INDEX IF NOT EXISTS cases_status ON cases(status);
CREATE TABLE IF NOT EXISTS actions(
  case_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL,
  content_hash TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(case_id, kind, target, content_hash));
CREATE TABLE IF NOT EXISTS identities(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started INTEGER, finished INTEGER, outcome TEXT, counts TEXT, error TEXT);
"""
JSON_FIELDS = ('repro', 'links', 'extra', 'fixed_by')


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()
        os.chmod(path, 0o600)

    def close(self):
        self.db.close()

    ADDED_COLUMNS = {'public_title': "TEXT NOT NULL DEFAULT ''", 'reported_hash': "TEXT NOT NULL DEFAULT ''"}

    def _migrate(self):
        """Add columns that later versions introduced to a store an earlier version created."""
        have = {r['name'] for r in self.db.execute('PRAGMA table_info(cases)')}
        for name, decl in self.ADDED_COLUMNS.items():
            if name not in have:
                self.db.execute(f'ALTER TABLE cases ADD COLUMN {name} {decl}')
                if name == 'reported_hash':
                    # Older versions reported every verdict in the run that made it.
                    self.db.execute('UPDATE cases SET reported_hash=triaged_hash')
        # Issues opened before 'create-labels' was recorded: they were opened with the fix-lane
        # labels for a bug (enhancement for an idea), so triage owns those.
        for r in self.db.execute("SELECT a.case_id, a.target, a.content_hash, a.at, c.kind, c.area FROM actions a "
                                 "JOIN cases c ON c.id=a.case_id WHERE a.kind='create' AND NOT EXISTS (SELECT 1 FROM "
                                 "actions b WHERE b.case_id=a.case_id AND b.kind='create-labels' AND b.target=a.target)"
                                 ).fetchall():
            route = ROUTES.get(r['area'], (None,))[0]
            labels = (['bug', AGENT_FIX] if r['kind'] == 'bug' else ['enhancement']) + ([route] if route else [])
            self.db.execute('INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?)',
                            (r['case_id'], 'create-labels', r['target'], ','.join(labels), r['content_hash'], r['at']))
        self.db.commit()

    def scratch_copy(self):
        """An in-memory copy for a dry run: it triages and plans, and nothing is kept."""
        mem = sqlite3.connect(':memory:')
        self.db.backup(mem)
        mem.row_factory = sqlite3.Row
        copy = Store.__new__(Store)
        copy.db = mem
        return copy

    def remember_identities(self, names):
        """Every name and handle any source ever showed, so the privacy guard still knows a
        member's name on a run where their source could not be read."""
        self.db.executemany('INSERT OR IGNORE INTO identities VALUES(?)',
                            [(n.strip(),) for n in names if n and len(n.strip()) >= 3])
        self.db.commit()
        return [r[0] for r in self.db.execute('SELECT name FROM identities')]

    def _row(self, r):
        if r is None:
            return None
        d = dict(r)
        for k in JSON_FIELDS:
            d[k] = json.loads(d[k])
        return d

    def get(self, cid):
        return self._row(self.db.execute('SELECT * FROM cases WHERE id=?', (cid,)).fetchone())

    def cases(self, where='1', args=()):
        return [self._row(r) for r in self.db.execute(f'SELECT * FROM cases WHERE {where} ORDER BY first_seen, id', args)]

    def pending(self):
        """Cases whose current content has not been triaged (new, or changed since)."""
        # Held cases wait for the PM (approve or dismiss); new content never releases them.
        return self.cases("parent='' AND status NOT IN ('closed','duplicate','held') AND triaged_hash<>content_hash")

    def upsert(self, obs, now=None):
        """Insert or refresh one observation. Returns (case_id, 'new'|'changed'|'same').

        A changed content hash sends a case back to triage (unless it is closed or merged
        into a parent). A new observation whose dedupe key matches an open case becomes a
        duplicate of it straight away (code dedupe, before any model sees it).
        """
        now = int(time.time()) if now is None else now
        cid = case_id(obs['source'], obs['source_id'])
        h = content_hash(obs.get('kind'), obs.get('title'), obs.get('text'), obs.get('app_version'),
                         obs.get('platform'), obs.get('extra', {}).get('hash_parts'))
        prior = self.get(cid)
        fields = {k: obs.get(k, '') for k in ('title', 'text', 'app_version', 'platform')}
        if prior is None:
            twin = self.db.execute(
                f"SELECT id FROM cases WHERE dedupe_key=? AND id<>? AND parent='' AND status IN "
                f"({','.join('?' * len(OPEN_STATUSES))}) ORDER BY first_seen LIMIT 1",
                (obs['dedupe_key'], cid, *OPEN_STATUSES)).fetchone()
            self.db.execute(
                'INSERT INTO cases(id,source,source_id,privacy,kind,title,text,app_version,platform,dedupe_key,'
                'reporters,links,extra,content_hash,first_seen,updated,status,parent) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (cid, obs['source'], obs['source_id'], obs['privacy'], obs.get('kind') or 'bug',
                 fields['title'], fields['text'], fields['app_version'], fields['platform'], obs['dedupe_key'],
                 int(obs.get('reporters', 1)), json.dumps(obs.get('links', [])), json.dumps(obs.get('extra', {})),
                 h, now, now, 'duplicate' if twin else 'new', twin[0] if twin else ''))
            if twin:
                self._touch(twin[0], now)
            self.db.commit()
            return cid, 'new'
        if prior['content_hash'] == h:
            # Labels and links can change without the content: keep them current for the next plan.
            self.db.execute('UPDATE cases SET links=?, extra=? WHERE id=?',
                            (json.dumps(obs.get('links', [])), json.dumps(obs.get('extra', {})), cid))
            self.db.commit()
            return cid, 'same'
        # A changed hash is what sends it back to triage (see Store.pending); status stays.
        self.db.execute(
            'UPDATE cases SET kind=?,title=?,text=?,app_version=?,platform=?,links=?,extra=?,content_hash=?,'
            'reporters=?,updated=? WHERE id=?',
            (obs.get('kind') or prior['kind'], fields['title'], fields['text'], fields['app_version'],
             fields['platform'], json.dumps(obs.get('links', [])), json.dumps(obs.get('extra', {})), h,
             int(obs.get('reporters', 1)), now, cid))
        if prior['parent']:
            self._touch(prior['parent'], now)
        self.db.commit()
        return cid, 'changed'

    def _touch(self, parent, now):
        """A duplicate arrived or grew. More reporters can lift an idea over the issue bar,
        so an idea is triaged again."""
        self.db.execute("UPDATE cases SET updated=?, triaged_hash=CASE WHEN kind='idea' THEN '' ELSE triaged_hash "
                        "END WHERE id=?", (now, parent))

    def root(self, cid):
        """Follow duplicate links to the case that stands for them all."""
        seen = set()
        while cid and cid not in seen:
            seen.add(cid)
            row = self.db.execute('SELECT parent FROM cases WHERE id=?', (cid,)).fetchone()
            if row is None or not row['parent']:
                return cid if row is not None else None
            cid = row['parent']
        return None

    def family(self, cid):
        """The case and every case merged into it, at any depth."""
        out, todo = [], [cid]
        while todo:
            c = self.get(todo.pop())
            if c and c['id'] not in {o['id'] for o in out}:
                out.append(c)
                todo += [r['id'] for r in self.db.execute('SELECT id FROM cases WHERE parent=?', (c['id'],))]
        return out

    def total_reporters(self, cid):
        """Reporters across a case and its duplicates; each case's `reporters` is its own count."""
        return sum(c['reporters'] for c in self.family(cid))

    def update(self, cid, **fields):
        for k in JSON_FIELDS:
            if k in fields:
                fields[k] = json.dumps(fields[k])
        bad = set(fields) - {'kind', 'status', 'public_title', 'summary', 'repro', 'area', 'app_version', 'platform', 'evidence',
                             'severity', 'links', 'extra', 'triaged_hash', 'parent', 'issue', 'fixed_by', 'draft',
                             'note', 'approved', 'attempts'}
        if bad:
            raise ValueError(f'unknown case fields: {sorted(bad)}')
        if 'status' in fields and fields['status'] not in STATUSES:
            raise ValueError('unknown status')
        if 'kind' in fields and fields['kind'] not in KINDS:
            raise ValueError('unknown kind')
        fields['updated'] = int(time.time())
        cols = ','.join(f'{k}=?' for k in fields)
        self.db.execute(f'UPDATE cases SET {cols} WHERE id=?', (*fields.values(), cid))
        self.db.commit()

    def merge_into(self, child, parent):
        """Mark `child` a duplicate of `parent` (or of the case `parent` itself merged into)."""
        parent = self.root(parent)
        if self.get(child) is None or parent is None or parent == child:
            raise ValueError('unknown case or a merge into itself')
        self.update(child, status='duplicate', parent=parent)
        # The PM hears about the merge, even when the child's own verdict was reported before.
        self.db.execute("UPDATE cases SET reported_hash='' WHERE id=?", (child,))
        self._touch(parent, int(time.time()))
        self.db.commit()
        return parent

    def done(self, cid, kind, target, h):
        return self.db.execute('SELECT 1 FROM actions WHERE case_id=? AND kind=? AND target=? AND content_hash=?',
                               (cid, kind, target, h)).fetchone() is not None

    def record_action(self, cid, kind, target, detail, h):
        self.db.execute('INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?)',
                        (cid, kind, target, detail, h, int(time.time())))
        self.db.commit()

    def record_label_change(self, cid, issue, added, removed, h):
        """One label change on an issue: a history row that is never dropped (its key carries a
        unique suffix) for ownership, plus a once-per-verdict 'label-verdict' marker that stops
        further additions for the same verdict."""
        detail = ','.join(list(added) + ['-' + r for r in removed])
        self.db.execute('INSERT INTO actions VALUES(?,?,?,?,?,?)',
                        (cid, 'label' if added else 'label-removed', str(issue), detail, f'{h}:{time.time_ns()}',
                         int(time.time())))
        self.db.execute('INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?)',
                        (cid, 'label-verdict', str(issue), detail, h, int(time.time())))
        self.db.commit()

    def unreported(self):
        """Verdicts no delivered PM message has carried yet."""
        return self.cases("triaged_hash<>'' AND reported_hash<>triaged_hash")

    def mark_reported(self):
        self.db.execute("UPDATE cases SET reported_hash=triaged_hash WHERE triaged_hash<>''")
        self.db.commit()

    def labels_added(self, cid, issue=None):
        """Labels triage itself put on this case's issue and still owns: added by triage, not
        since removed by triage, and not since seen gone (a person took it off; if one comes
        back, it is theirs)."""
        out = set()
        target = '' if issue is None else ' AND target=?'
        args = (cid,) if issue is None else (cid, str(issue))
        for r in self.db.execute("SELECT detail FROM actions WHERE case_id=? AND kind IN "
                                 "('label','label-removed','create-labels','label-gone')" + target +
                                 " ORDER BY at, rowid", args):
            for x in filter(None, r['detail'].split(',')):
                if x.startswith('-'):
                    out.discard(x[1:])   # once triage took it off, a later one is a person's
                else:
                    out.add(x)
        return out

    def labels_gone(self, cid, issue, labels):
        """Record that labels triage owned are no longer on the issue."""
        self.db.execute('INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?)',
                        (cid, 'label-gone', str(issue), ','.join('-' + x for x in sorted(labels)),
                         f'gone:{time.time_ns()}', int(time.time())))
        self.db.commit()

    def actions(self, since=0):
        return [dict(r) for r in self.db.execute('SELECT * FROM actions WHERE at>=? ORDER BY at', (since,))]

    def last_errors(self):
        row = self.db.execute("SELECT counts FROM runs WHERE outcome='ok' ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row['counts']).get('errors', {}) if row else {}

    def start_run(self):
        cur = self.db.execute('INSERT INTO runs(started) VALUES(?)', (int(time.time()),))
        self.db.commit()
        return cur.lastrowid

    def finish_run(self, run, outcome, counts, error=''):
        self.db.execute('UPDATE runs SET finished=?,outcome=?,counts=?,error=? WHERE id=?',
                        (int(time.time()), outcome, json.dumps(counts), error, run))
        self.db.commit()

    def counts(self):
        out = {}
        for r in self.db.execute("SELECT source, kind, status, count(*) n FROM cases GROUP BY 1,2,3"):
            out.setdefault(r['source'], {}).setdefault(r['kind'], {})[r['status']] = r['n']
        return out
