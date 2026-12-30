#!/usr/bin/env python3
"""A test may only reach this computer. sandbox.py installs this guard as sitecustomize for Python and puts
wrappers for ssh, scp, sftp and ssh-keyscan first on PATH (rsync uses ssh too). They refuse anything else and note
it, and sandbox.py then fails the test that was running. Only Python's connections to public addresses are refused
without a note: a server the tests start downloads its app lists there.

It's a safety net. It can't catch isolated Python (-I), a datagram sent over a connected socket, a program called by its
full path or without this PATH, or one that outlives the run. On Linux, scripts/test-offline.sh stops those too."""
import os  # the others are loaded when needed: this runs at the start of every Python the tests start
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CALLS = os.path.join(HERE, "calls")
EXAMPLES = ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")  # reserved: nothing is there


def elsewhere(host):
    """The addresses of HOST, once looked up, that aren't this computer. A name that isn't found may be at the next try."""
    import ipaddress
    from _socket import getaddrinfo  # a test may have replaced the one in socket
    host = host.strip("[]").rstrip(".")
    if host.lower().endswith(".invalid"):
        return []
    try:
        found = {info[4][0] for info in getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return [ipaddress.ip_address("169.254.0.0")]  # somewhere on this network
    ips = [ipaddress.ip_address(ip.partition("%")[0]) for ip in found]
    return [ip for ip in ips if not (ip.is_loopback or ip.is_unspecified or
                                     any(ip in ipaddress.ip_network(n) for n in EXAMPLES))]


def refuse(what):
    with open(CALLS, "a", encoding="utf-8") as calls:
        calls.write(" ".join(what.split())[:400] + "\n")


def on_event(event, args):
    """An audit hook: Python calls it before everything it sends or connects. Connecting a datagram socket sends nothing."""
    if (event in ("socket.sendto", "socket.sendmsg") or event == "socket.connect" and args[0].type != 2) and isinstance(args[1], tuple):
        found = elsewhere(str(args[1][0]))
        if not all(ip.is_global and not ip.is_multicast for ip in found):  # headsets answer to a multicast address
            refuse(f"a connection to {args[1][0]} port {args[1][1]}")
        if found:
            raise ConnectionRefusedError("A test may only reach this computer")


def prints_config(args):
    """Recognize the option prefixes used by the tests, stopping before a destination or command."""
    options = iter(args)
    for flag in options:
        if flag == "-G":
            return True
        if flag in ("-F", "-o"):
            next(options, None)  # an option value cannot select print mode
        elif flag not in ("-v", "-vv", "-vvv"):
            return False
    return False


def main(real, args):
    import subprocess
    name = os.path.basename(real)
    if name in ("scp", "sftp"):  # they start ssh: this one, which then decides
        os.execv(real, [name, "-S", os.path.join(HERE, "ssh"), *args])
    if name == "ssh-keyscan":
        import getopt
        hosts = ",".join(getopt.getopt(args, "46cDHqvf:O:p:T:t:")[1])
        fine = "-f" not in args and hosts and not any(elsewhere(host) for host in hosts.split(","))
    else:  # ssh says itself where it would go, without this person's settings, in which `frame` has an address
        prints = args[:1] == ["-V"] or prints_config(args)
        args = ["-F", "/dev/null", *args]
        if prints:
            os.execv(real, [name, *args])
        asked = subprocess.run([real, "-G", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        says = dict(line.split(" ", 1) for line in asked.stdout.splitlines() if " " in line)
        fine = not asked.returncode and "hostname" in says and not elsewhere(says["hostname"]) and not any(
            says.get(way, "none") != "none" for way in ("proxyjump", "proxycommand"))
    if fine:
        os.execv(real, [name, *args])
    refuse(" ".join([name, *args]))
    sys.exit(f"{name}: a test tried to reach another computer")


if __name__ == "sitecustomize":
    sys.addaudithook(on_event)
elif __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
