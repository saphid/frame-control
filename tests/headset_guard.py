#!/usr/bin/env python3
"""Keeps every test off real headsets. sandbox.py puts copies of this file where the tests and the programs they start
find them: as ssh, scp, sftp and ssh-keyscan, first on PATH (rsync uses ssh too), and as sitecustomize, which every
Python loads. They refuse to connect to a headset and note it, and sandbox.py then fails the test that was running.
Loopback works, and so do addresses where nothing can be: *.invalid and the ones reserved for examples."""
import os  # the others are loaded when needed: this runs at the start of every Python the tests start
import sys

CALLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls")
PORTS = (22, 32000)  # SSH, and SteamOS's pairing service
NOBODY = ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
OPTIONS = {"ssh": "B:b:c:D:E:e:F:I:i:J:L:l:m:O:o:P:p:Q:R:S:W:w:46AaCfGgKkMNnqsTtVvXxYy",
           "scp": "c:D:F:i:J:l:o:P:S:X:346ABCOpqRrsTv", "sftp": "B:b:c:D:F:i:J:l:o:P:R:S:s:X:46AaCfNpqrv"}


def harmless(host):
    host = host.rpartition("@")[2].partition("%")[0].rstrip(".").lower()
    if host == "localhost" or host.endswith(".invalid"):
        return True
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or any(ip in ipaddress.ip_network(net) for net in NOBODY)


def refuse(what):
    with open(CALLS, "a", encoding="utf-8") as calls:
        calls.write(" ".join(what.split())[:400] + "\n")


def on_event(event, args):
    """An audit hook: Python calls it before every connection it makes."""
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][1] in PORTS and not harmless(str(args[1][0])):
        refuse(f"a connection to {args[1][0]} port {args[1][1]}")
        raise ConnectionRefusedError("A test tried to reach a headset")


def main(name, args):
    import getopt
    import shutil
    try:
        options, rest = getopt.getopt(args, OPTIONS.get(name, ""))
    except getopt.GetoptError:
        options, rest = [], []
    names = [v.partition("=")[2] for k, v in options if k == "-o" and v.lower().startswith("hostname=")] or rest[:1]
    if name == "ssh" and {"-G", "-V"} & {k for k, _ in options} or name in OPTIONS and names and harmless(names[0]):
        here = os.path.dirname(CALLS)
        real = shutil.which(name, path=os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != here))
        os.execv(real, [name, "-F", "/dev/null", *args])  # without this person's settings, where `frame` has an address
    refuse(" ".join([name, *args]))
    sys.exit(f"{name}: a test tried to reach a headset")


if __name__ == "sitecustomize":
    sys.addaudithook(on_event)
elif __name__ == "__main__":
    main(os.path.basename(sys.argv[0]), sys.argv[1:])
