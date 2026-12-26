"""Setup in a terminal, from every way of finding an address to every write: the SSH alias, a saved
key and the Developer Mode password. Runs frame_connect.main() against a simulated network.

Run: python3 -m unittest discover -s tests -p "test_terminal_paths.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import itertools
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_devices as fd  # noqa: E402
import frame_discovery as discovery  # noqa: E402
import frame_link as fl  # noqa: E402

BEFORE, HERE, NEWER, OLD = "10.0.0.5", "192.168.1.60", "192.168.1.70", "192.168.1.50"
OURS = "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
OTHER = OURS.replace("GFh", "GJi")
FOUND_BY = ("typed", "typed at the prompt", "set up before", "announced IP", "announced name", "frame.local", "alias", "last IP")
SAVED = ("nothing", "the app's key", "known_hosts", "lost", "the app's key, and known_hosts has another computer there")
ANSWERS = ("the Frame", "another computer", "pairing only", "a name for both, the other first", "a name for both, the Frame first")
THEN = ("key login works", "pairing approved", "no", "end of input", "Ctrl-C at the question", "yes", "yes, wrong password", "yes, Ctrl-C at ssh")
MEANWHILE = ("nothing", "a newer connection", "another user")


class EveryPath(unittest.TestCase):
    def run_setup(self, found_by, saved, answers, then, meanwhile):
        named = answers.startswith("a name")
        name = {"announced name": "frame.local", "frame.local": "frame.local", "alias": "frame"}.get(found_by)
        host = name or HERE
        ips = {host: ([OLD, HERE] if "other first" in answers else [HERE, OLD]) if named else [HERE]}
        shows = {HERE: OTHER if answers == "another computer" else OURS, OLD: OTHER}
        up = {(ip, p) for ip in (HERE, *([OLD] if named else [])) for p in (22, 32000)
              if not (answers == "pairing only" and p == 22) and not (ip == OLD and p == 32000)}
        setup_before = found_by == "set up before"
        sent, logins, said, late = [], [], [], []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": d + "/data"}):
            home = Path(d)
            known = home / "known_hosts"
            (home / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")

            def known_keys(host, port=22):
                lines = known.read_text(encoding="utf-8").splitlines() if known.exists() else []
                return [tuple(line.split()[1:3]) for line in lines if fc.known_name(host, port) in line.split()[0].split(",")]

            def newer():
                """The app saves something in the wizard, once this has started."""
                if meanwhile == "nothing" or late:
                    return
                at = (NEWER, 2222) if meanwhile == "a newer connection" else fc.split_port(fc.configured_host() or BEFORE)
                fc.write_config(*at, "deck")
                late.append(fc.CONFIG.read_text(encoding="utf-8"))

            def answer(question=""):
                if "password" not in question:
                    return HERE if found_by == "typed at the prompt" and not any("asked" in s for s in said) and not said.append("asked") else ""
                sent.append(question)
                newer()
                if then == "end of input":
                    raise EOFError
                if then == "Ctrl-C at the question":
                    raise KeyboardInterrupt
                return "y" if then.startswith("yes") else ""

            def login(args, **_):
                check = next(a.split("=")[1] for a in args if a.startswith("StrictHostKeyChecking"))
                file = next((Path(a.split("=", 1)[1].strip('"')) for a in args if a.startswith("UserKnownHostsFile")), known)
                keys = [tuple(line.split()[1:3]) for line in file.read_text(encoding="utf-8").splitlines()] if file != known else ()
                logins.append((args[-2], check, keys))
                if then == "yes, Ctrl-C at ssh":
                    raise KeyboardInterrupt
                return mock.Mock(returncode=0 if then == "yes" and (answers == "pairing only" or meets(args[-2].partition("@")[2], 22, check, keys)) else 255)

            def meets(at, port, check, keys):
                """Whether ssh goes on with the key it's shown there. The first IP that answers is the one it meets."""
                ip = next((ip for ip in fc.resolved_ips(at) if (ip, port) in up), None)
                if keys:
                    return bool(ip) and ("ssh-ed25519", shows[ip]) in keys
                if check == "accept-new" and ip and not known_keys(at, port):  # as ssh saves it on first contact
                    with known.open("a", encoding="utf-8") as f:
                        f.write(f"{fc.known_name(at, port)} ssh-ed25519 {shows[ip]}\n")
                return bool(ip) and ("ssh-ed25519", shows[ip]) in known_keys(at, port)

            def key_login(at, port, user, keys=()):
                newer()
                if answers == "pairing only" and (then in ("pairing approved", "yes")):
                    return bool(logins)
                return meets(at, port, "yes" if keys is None or known_keys(at, port) else "accept-new", keys) and (then == "key login works" or then == "yes" and bool(logins))
            with mock.patch.multiple(fc, SSH_DIR=home, CONFIG=home / "config", KEY=home / "key", make_key=mock.Mock(), say=said.append, wont_start=lambda *_: None, app_has_key=lambda: saved.startswith("the app's key"),
                                     known_keys=known_keys, together=lambda check, items: [check(i) for i in items], key_login_works=key_login,
                                     resolved_ips=lambda h: ips.get(h, [h] if not h[0].isalpha() or ":" in h else []),
                                     is_devkit=lambda h, *a, **k: any((i, 32000) in up for i in fc.resolved_ips(h)),
                                     port_open=lambda h, p=22, timeout=3: any((i, p) in up for i in fc.resolved_ips(h)),
                                     reachable=lambda h, p: fc.port_open(h, p) or fc.port_open(h, 32000),
                                     pair_with_devkit=lambda h, p, u, *_: (u, None if then == "pairing approved" else "refused")), \
                    mock.patch.object(fc.subprocess, "run", side_effect=login), mock.patch("builtins.input", side_effect=answer), \
                    mock.patch.object(fc.frame_host, "make_private", return_value=True), \
                    mock.patch.object(fl, "matches_pinned_key", side_effect=lambda ip, p, keys: (ip, p) in up and
                                      ("ssh-ed25519", fd.fingerprint(shows[ip])) in keys), \
                    mock.patch.object(discovery, "discover_devkit", return_value=[
                        {"host": name, "ips": ips[host], "prefill": []}] if found_by.startswith("announced") else []):
                if saved != "nothing" or setup_before:
                    fc.write_config(HERE if setup_before else BEFORE)
                if saved == "known_hosts":
                    known.write_text(f"{HERE if setup_before else BEFORE} ssh-ed25519 {OURS}\n", encoding="utf-8")
                if "another computer" in saved:
                    known.write_text(f"nas.local,{HERE} ssh-ed25519 {OTHER} the NAS\n# mine\n", encoding="utf-8")
                last = [HERE] if found_by == "last IP" else []

                def paired_headset(configured):
                    if saved == "lost":
                        raise ValueError("it's missing or damaged")
                    if saved.startswith("the app's key"):
                        return [("ssh-ed25519", OURS)], last
                    return known_keys(*fc.split_port(configured)) if configured else [], last
                with mock.patch.object(fc, "paired_headset", side_effect=paired_headset):
                    before = fc.CONFIG.read_text(encoding="utf-8") if fc.CONFIG.exists() else ""
                    lines = known.read_text(encoding="utf-8") if known.exists() else ""
                    try:
                        code = fc.main([HERE] if found_by == "typed" else [])
                    except SystemExit as e:
                        code = e.code
                return {"code": code, "before": before, "after": fc.CONFIG.read_text(encoding="utf-8") if fc.CONFIG.exists() else "", "at": fc.configured_host(), "questions": sent, "logins": logins, "late": late,
                        "known_hosts": (lines, known.read_text(encoding="utf-8") if known.exists() else ""),
                        "saved": {i: known_keys(i) for i in (HERE, OLD, host)}, "said": said}

    def test_every_path(self):
        count = reached = 0
        for found_by, saved, answers, then, meanwhile in itertools.product(FOUND_BY, SAVED, ANSWERS, THEN, MEANWHILE):
            typed, named = found_by.startswith("typed"), answers.startswith("a name")
            if named and found_by not in ("announced name", "frame.local", "alias") or \
                    "another computer" in saved and (named or found_by not in ("typed", "set up before", "announced IP")) or \
                    found_by == "last IP" and saved not in ("the app's key", "lost"):
                continue  # these can't happen
            count += 1
            with self.subTest(found_by=found_by, saved=saved, answers=answers, then=then, meanwhile=meanwhile):
                r = self.run_setup(found_by, saved, answers, then, meanwhile)
                by_ssh = saved == "known_hosts" and found_by == "set up before"  # it has a key for that address, and checks it itself
                held = saved not in ("nothing", "lost") and not typed and not by_ssh  # to the saved key
                self.assertTrue(r["known_hosts"][1].startswith(r["known_hosts"][0]), r)  # only ever added to
                if saved == "lost" and found_by != "typed":  # stops before it changes, saves or asks anything
                    self.assertEqual((r["code"], r["after"], r["questions"], r["logins"], any(r["saved"].values())), (2, r["before"], [], [], False), r)
                    continue
                if held and OTHER in r["known_hosts"][1][len(r["known_hosts"][0]):]:
                    self.fail(f"another computer's key was saved: {r}")
                # At most one question, and a login only after a yes, to exactly the address it named.
                self.assertLessEqual(len(r["questions"]), 1, r)
                self.assertEqual(len(r["logins"]), int(then.startswith("yes") and bool(r["questions"])), r)
                for (at, check, keys), question in zip(r["logins"], r["questions"]):
                    user, _, host = at.partition("@")
                    self.assertIn(f" to {user} at {host}?", question)
                    if held:
                        self.assertEqual(check, "yes", r)
                        self.assertEqual(keys, [("ssh-ed25519", OURS)], r)
                        self.assertIn(host, (HERE, "frame.local", "frame"))
                        self.assertFalse(named and host != HERE, "ssh could connect to the other computer")
                # Whether this address may be used at all. One set up before is, but only with its key: see check.
                right_key = answers == "the Frame" or named
                usable = right_key or not held or found_by == "set up before"
                if not usable:
                    self.assertEqual((r["code"], r["after"], r["questions"], r["logins"]), (1, r["before"], [], []), r)
                    continue
                reached += 1
                works = then == "pairing approved" or then in ("key login works", "yes") and (right_key or not held and not by_ssh or answers == "pairing only") and \
                    not (then == "key login works" and answers == "pairing only")
                if typed and "another computer" in saved and answers == "the Frame" and then != "pairing approved":
                    works = False  # a first connection there, and ssh knows that address as another computer
                self.assertEqual(r["code"], 0 if works and not r["late"] else 1, r)
                self.assertEqual(bool(r["late"]), meanwhile != "nothing", r)
                if r["late"]:
                    self.assertEqual(r["after"], r["late"][0], r)  # what the app saved stays, to the letter
                    if works or typed and then in ("yes", "yes, wrong password"):
                        self.assertTrue(any("so that one was kept: deck at" in line for line in r["said"]), r)
                elif works:
                    self.assertIn(r["at"], (HERE, "frame.local", "frame"))
                    if held:
                        self.assertIn(("ssh-ed25519", OTHER if "another computer" in saved else OURS), r["saved"][r["at"]], r)
                elif typed and then in ("yes", "yes, wrong password"):
                    self.assertEqual(r["at"], HERE, r)  # typed and confirmed: kept for the next try
                else:
                    self.assertEqual(r["after"], r["before"], r)  # no write at all, so nothing for the app to pick up
        self.assertGreater(count, 1000)
        self.assertGreater(reached, 700)

    def test_the_app_can_name_the_user(self):
        import server_ssh
        for env, expected in ({}, []), ({"FRAME_USER": "deck"}, ["--user", "deck"]):
            opened = []
            with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules["server"].__dict__ if "server" in sys.modules else {}, {}):
                if not env:
                    os.environ.pop("FRAME_USER", None)
                real = server_ssh._get
                with mock.patch.object(server_ssh, "_get", side_effect=lambda name: opened.append if name == "terminal" else real(name)):
                    server_ssh.open_setup("frame-7", HERE)
            self.assertEqual(opened[0][opened[0].index("--alias"):], ["--alias", "frame-7", *expected, HERE])
        with mock.patch.multiple(fc, FRAME_USER="steamos", USER_FROM_ENV=False, FRAME_ALIAS=fc.FRAME_ALIAS, BEGIN=fc.BEGIN, END=fc.END), \
                mock.patch.object(fc, "pick_host", return_value=None) as pick, mock.patch.object(fc, "say"), mock.patch("builtins.input", return_value=""):
            self.assertEqual(fc.main(["--alias", "frame-7", "--user", "deck", HERE]), 1)
            self.assertEqual((fc.FRAME_USER, fc.USER_FROM_ENV, pick.call_args.args), ("deck", True, (HERE,)))
            with self.assertRaises(SystemExit):
                fc.main(["--user", "-oProxyCommand=x"])


if __name__ == "__main__":
    unittest.main()
