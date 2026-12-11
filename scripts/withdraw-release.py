#!/usr/bin/env python3
"""Withdraw a bad published release so no copy is offered it and copies running it
offer the rollback (docs/releasing.md, "Release health and withdrawal").

    scripts/withdraw-release.py v0.4.68 [--rollback-to v0.4.67] [--reason "installs fail"]
    scripts/withdraw-release.py v0.4.68 --execute --confirm v0.4.68

Without --execute it is a dry run: it reads the releases and prints what it would do,
and changes nothing. With --execute (and --confirm repeating the tag) it:

1. makes the rollback release GitHub's latest, if the withdrawn one is latest now, so
   copies on older versions stop being offered it (they read latest/download/update.json);
2. replaces the withdrawn release's update.json with the same manifest plus
   "withdrawn": true and "rollback_to": "<version>", which copies running it read at
   each update check (app/updater.js withdrawal()) to show the rollback banner;
3. puts a "> **WITHDRAWN" notice first in its release notes, which the app's release
   list and scripts/publish-release.sh both recognise.

Nothing is deleted: the installers stay, so anyone can still download them by hand.
The original update.json and notes are saved in --backup-dir first. This script never
runs by itself: scripts/release-health.py only suggests it, and whether a release is
withdrawn is the maintainer's decision.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

REPO = 'saphid/frame-control'
VERSION_RE = re.compile(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?')
NOTICE = '> **WITHDRAWN'


def version_key(v):
    m = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-(.+))?', v)
    return (int(m[1]), int(m[2]), int(m[3]), 0 if m[4] else 1, m[4] or '') if m else (-1,)


def tag_version(tag):
    v = str(tag or '').strip()
    v = v[1:] if v[:1] in 'vV' else v
    return v if VERSION_RE.fullmatch(v) else None


def withdrawn(release):
    return (release.get('body') or '').lstrip().startswith(NOTICE)


class Gh:
    """The few GitHub REST calls this needs, through `gh api`."""

    def __init__(self, repo=REPO):
        self.repo = repo

    def _api(self, *args, data=None):
        r = subprocess.run(['gh', 'api', *args], input=data, capture_output=True, check=False)
        if r.returncode:
            raise SystemExit(f"gh api {' '.join(args[:3])} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
        return r.stdout

    def releases(self):
        out = self._api('--paginate', f'repos/{self.repo}/releases?per_page=100', '--jq', '.[]')
        return [json.loads(line) for line in out.decode().splitlines() if line.strip()]

    def latest_tag(self):
        return json.loads(self._api(f'repos/{self.repo}/releases/latest')).get('tag_name')

    def asset_bytes(self, asset_id):
        return self._api('-H', 'Accept: application/octet-stream', f'repos/{self.repo}/releases/assets/{asset_id}')

    def delete_asset(self, asset_id):
        self._api('-X', 'DELETE', f'repos/{self.repo}/releases/assets/{asset_id}')

    def upload_asset(self, release_id, name, body):
        return json.loads(self._api('-X', 'POST', '-H', 'Content-Type: application/json', '--input', '-',
                                    f'https://uploads.github.com/repos/{self.repo}/releases/{release_id}/assets?name={name}',
                                    data=body))

    def patch_release(self, release_id, **fields):
        args = []
        for k, v in fields.items():
            args += ['-F' if isinstance(v, bool) else '-f', f'{k}={str(v).lower() if isinstance(v, bool) else v}']
        return json.loads(self._api('-X', 'PATCH', f'repos/{self.repo}/releases/{release_id}', *args))


def asset(release, name):
    hits = [a for a in release.get('assets') or [] if a.get('name') == name]
    return hits[0] if len(hits) == 1 else None


def plan(gh, tag, rollback_to=None, reason=None):
    """What withdrawing tag would change, checked against the live releases. Read-only."""
    version = tag_version(tag)
    if not version:
        raise SystemExit(f'not a release tag: {tag!r}')
    releases = gh.releases()
    by_tag = {r.get('tag_name'): r for r in releases}
    bad = by_tag.get(f'v{version}')
    if not bad or bad.get('draft') or bad.get('prerelease'):
        raise SystemExit(f'v{version} is not a published release; nothing to withdraw')
    if not asset(bad, 'update.json'):
        raise SystemExit(f'v{version} has no update.json to mark withdrawn')
    manifest = json.loads(gh.asset_bytes(asset(bad, 'update.json')['id']))
    if not isinstance(manifest, dict) or tag_version(manifest.get('version')) != version:
        raise SystemExit(f"v{version}'s update.json is for {manifest.get('version') if isinstance(manifest, dict) else '?'}")
    if manifest.get('withdrawn') is True and withdrawn(bad):
        raise SystemExit(f'v{version} is already withdrawn')

    def usable(r):
        v = tag_version(r.get('tag_name'))
        return (v and not r.get('draft') and not r.get('prerelease') and not withdrawn(r)
                and version_key(v) < version_key(version))
    if rollback_to:
        target = tag_version(rollback_to)
        good = by_tag.get(f'v{target}') if target else None
        if not good or not usable(good):
            raise SystemExit(f'{rollback_to} must be a published, not withdrawn release older than v{version}')
    else:
        older = sorted((r for r in releases if usable(r)), key=lambda r: version_key(tag_version(r['tag_name'])))
        if not older:
            raise SystemExit(f'no published release older than v{version} to roll back to')
        good = older[-1]
        target = tag_version(good['tag_name'])
    for name in ('update.json', 'SHA256SUMS'):
        if not asset(good, name):
            raise SystemExit(f'v{target} has no {name}, so the app could not roll back to it')

    new_manifest = dict(manifest, withdrawn=True, rollback_to=target)
    why = f': {reason.strip()}' if reason and reason.strip() else ''
    notice = (f"{NOTICE}{why}** This release was withdrawn. Frame Control offers a rollback to "
              f"[v{target}](https://github.com/{REPO}/releases/tag/v{target}); see "
              f"[Rolling back](https://github.com/{REPO}/blob/main/docs/rollback.md).")
    body = bad.get('body') or ''
    latest = gh.latest_tag()
    return {
        'version': version, 'rollback_to': target, 'release_id': bad['id'], 'rollback_release_id': good['id'],
        'latest_now': latest, 'make_rollback_latest': latest == f'v{version}',
        'manifest_asset_id': asset(bad, 'update.json')['id'],
        'manifest_before': manifest, 'manifest_after': new_manifest,
        'notes_before': body, 'notes_after': body if withdrawn(bad) else f'{notice}\n\n{body}'.rstrip() + '\n',
    }


def manifest_bytes(m):
    return (json.dumps(m, indent=1) + '\n').encode()


def describe(p):
    lines = [f"withdraw v{p['version']}, rolling back to v{p['rollback_to']}"]
    if p['make_rollback_latest']:
        lines.append(f"  1. make v{p['rollback_to']} GitHub's latest release (now {p['latest_now']})")
    else:
        lines.append(f"  1. leave latest as {p['latest_now']} (v{p['version']} isn't latest)")
    lines.append(f"  2. replace v{p['version']}'s update.json (asset {p['manifest_asset_id']}) with:")
    lines += ['     ' + line for line in manifest_bytes(p['manifest_after']).decode().splitlines()]
    if p['notes_after'] != p['notes_before']:
        lines.append(f"  3. put this first in v{p['version']}'s notes:")
        lines.append('     ' + p['notes_after'].split('\n', 1)[0])
    else:
        lines.append(f"  3. v{p['version']}'s notes already start with the notice")
    return '\n'.join(lines)


def execute(gh, p, backup_dir):
    """Applies the plan; saves what it replaces first. Order: stop new offers, then tell the
    copies already running it, then the notes."""
    os.makedirs(backup_dir, exist_ok=True)
    stem = os.path.join(backup_dir, f"v{p['version']}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    with open(stem + '-update.json', 'wb') as f:
        f.write(manifest_bytes(p['manifest_before']))
    with open(stem + '-notes.md', 'w', encoding='utf-8') as f:
        f.write(p['notes_before'])
    if p['make_rollback_latest']:
        gh.patch_release(p['rollback_release_id'], make_latest='true')
        print(f"made v{p['rollback_to']} the latest release")
    body = manifest_bytes(p['manifest_after'])
    gh.delete_asset(p['manifest_asset_id'])
    up = gh.upload_asset(p['release_id'], 'update.json', body)
    digest = 'sha256:' + hashlib.sha256(body).hexdigest()
    if up.get('name') != 'update.json' or up.get('size') != len(body) or up.get('digest') not in (None, digest):
        raise SystemExit('the uploaded update.json differs from what was sent; check the release by hand')
    if gh.asset_bytes(up['id']) != body:
        raise SystemExit('reading update.json back gave other bytes; check the release by hand')
    print(f"marked v{p['version']}'s update.json withdrawn, rollback_to {p['rollback_to']}")
    if p['notes_after'] != p['notes_before']:
        gh.patch_release(p['release_id'], body=p['notes_after'])
        print(f"added the WITHDRAWN notice to v{p['version']}'s notes")
    print(f'saved the originals as {stem}-update.json and {stem}-notes.md')


def main(argv=None, gh=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('tag', help='the release to withdraw, e.g. v0.4.68')
    ap.add_argument('--rollback-to', help='the release to roll back to (default: newest older published one)')
    ap.add_argument('--reason', help='a short public reason for the notes, e.g. "installs fail on Windows"')
    ap.add_argument('--execute', action='store_true', help='make the changes (default: dry run)')
    ap.add_argument('--confirm', help='with --execute: the same tag again')
    ap.add_argument('--backup-dir', default='withdrawn-release-backups')
    ap.add_argument('--json', action='store_true', help='print the plan as JSON (dry run)')
    args = ap.parse_args(argv)
    gh = gh or Gh()
    p = plan(gh, args.tag, args.rollback_to, args.reason)
    if not args.execute:
        print(json.dumps(p, indent=1) if args.json else describe(p))
        if not args.json:
            print(f"dry run: nothing changed. To do it: {sys.argv[0] if argv is None else 'withdraw-release.py'} "
                  f"{args.tag} --rollback-to v{p['rollback_to']} --execute --confirm {args.tag}")
        return 0
    if args.confirm != args.tag:
        raise SystemExit(f'--execute needs --confirm {args.tag}')
    print(describe(p))
    execute(gh, p, args.backup_dir)
    return 0


if __name__ == '__main__':
    sys.exit(main())
