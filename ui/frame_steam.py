#!/usr/bin/env python3
"""Runs ON the Frame (piped over SSH): read and drive the Steam client.

The Frame's Steam client starts with -cef-enable-debugging, so its UI's
JavaScript context ("SharedJSContext") answers the Chrome DevTools protocol on
127.0.0.1:8080. That context holds the library (appStore), downloads
(downloadsStore) and the SteamClient API. This file is a stdlib-only WebSocket
client for it, plus the few actions Frame Control needs.

Usage: python3 - owned            # owned games + download status, JSON
       python3 - install APPID    # start an install; reports the wizard state
       python3 - store APPID      # open the app's store page in the headset
Prints one JSON object. Errors are {"error": "..."} with exit status 1.
"""
import base64
import json
import os
import socket
import struct
import sys
import time


def __getattr__(name):
    # Keep cold imports minimal for bounded per-call RPC/event/diagnostic helpers.
    if name == "http":
        import http.client
        globals()["http"] = http
        return http
    if name == "subprocess":
        import subprocess
        globals()["subprocess"] = subprocess
        return subprocess
    if name == "urlsplit":
        from urllib.parse import urlsplit
        globals()["urlsplit"] = urlsplit
        return urlsplit
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _split_url(url):
    """Split http(s)/ws(s) URLs without cold-importing urllib.parse/ipaddress."""
    if not isinstance(url, str) or "://" not in url:
        return "", "", None, None, "", ""
    scheme, rest = url.split("://", 1)
    scheme = scheme.lower()
    if "#" in rest:
        rest = rest.split("#", 1)[0]
    query = ""
    if "?" in rest:
        rest, query = rest.split("?", 1)
    if "/" in rest:
        netloc, tail = rest.split("/", 1)
        path = "/" + tail
    else:
        netloc, path = rest, ""
    host_port = netloc.rsplit("@", 1)[-1]
    host = None
    port = None
    if host_port.startswith("["):
        end = host_port.find("]")
        if end > 1:
            host = host_port[1:end]
            after = host_port[end + 1:]
            if after.startswith(":") and after[1:].isascii() and after[1:].isdigit():
                port = int(after[1:])
            elif after:
                host = None
    elif ":" in host_port:
        h, p = host_port.rsplit(":", 1)
        if h and p.isascii() and p.isdigit():
            host, port = h, int(p)
    elif host_port:
        host = host_port
    return scheme, netloc, host, port, path, query


def _http_get_json(url, timeout=5):
    """Fetch a small JSON document over plain loopback HTTP without http.client."""
    scheme, netloc, host, port, path, query = _split_url(url)
    request_path = (path or "/") + (f"?{query}" if query else "")
    http_mod = globals().get("http")
    patched_http = (http_mod is not None and
                    not isinstance(getattr(http_mod.client, "HTTPConnection", None), type))
    if scheme == "https" or patched_http:
        import http.client
        client = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        connection = client(host, port, timeout=timeout)
        try:
            connection.request("GET", request_path)
            response = connection.getresponse()
            if response.status != 200:
                raise OSError(f"HTTP {response.status} {response.reason}")
            return json.load(response)
        except http.client.HTTPException as e:
            raise OSError(str(e)) from None
        finally:
            connection.close()
    if scheme != "http" or not host:
        raise OSError("invalid HTTP URL")
    sock = socket.create_connection((host, port or 80), timeout=timeout)
    try:
        sock.sendall((f"GET {request_path} HTTP/1.1\r\nHost: {netloc}\r\n"
                      "Connection: close\r\n\r\n").encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("connection closed before HTTP header")
            buf += chunk
            if len(buf) > 65536:
                raise OSError("oversized HTTP header")
        raw_head, body_buf = buf.split(b"\r\n\r\n", 1)
        lines = raw_head.split(b"\r\n")
        parts = lines[0].decode("latin-1").split(" ", 2)
        if len(parts) < 2 or not parts[1].isascii() or not parts[1].isdigit():
            raise OSError("malformed HTTP status line")
        status = int(parts[1])
        reason = parts[2] if len(parts) > 2 else ""
        if status != 200:
            raise OSError(f"HTTP {status} {reason}")
        headers = {}
        for line in lines[1:]:
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.strip().lower().decode("latin-1")] = v.strip().decode("latin-1")
        max_body = 32 * 1024 * 1024
        if "chunked" in headers.get("transfer-encoding", "").lower():
            out = bytearray()
            while True:
                while b"\r\n" not in body_buf:
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise OSError(f"IncompleteRead({len(out)} bytes read)")
                    body_buf += chunk
                    if len(body_buf) > max_body:
                        raise OSError("oversized HTTP chunk header")
                size_line, body_buf = body_buf.split(b"\r\n", 1)
                size_hex = size_line.split(b";", 1)[0].strip()
                try:
                    size = int(size_hex, 16)
                except ValueError:
                    raise OSError("malformed HTTP chunk size") from None
                if size < 0 or len(out) + size > max_body:
                    raise OSError("oversized HTTP chunked response")
                if size == 0:
                    break
                while len(body_buf) < size + 2:
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise OSError(f"IncompleteRead({len(out) + len(body_buf)} bytes read)")
                    body_buf += chunk
                out.extend(body_buf[:size])
                if body_buf[size:size + 2] != b"\r\n":
                    raise OSError("malformed HTTP chunk terminator")
                body_buf = body_buf[size + 2:]
            body = bytes(out)
        elif "content-length" in headers:
            raw_len = headers["content-length"]
            if not raw_len.isascii() or not raw_len.isdigit():
                raise OSError("malformed Content-Length")
            expected = int(raw_len)
            if expected > max_body:
                raise OSError("oversized HTTP response")
            out = bytearray(body_buf)
            while len(out) < expected:
                chunk = sock.recv(min(65536, expected - len(out)))
                if not chunk:
                    raise OSError(f"IncompleteRead({len(out)} bytes read, {expected - len(out)} more expected)")
                out.extend(chunk)
            body = bytes(out[:expected])
        else:
            out = bytearray(body_buf)
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                out.extend(chunk)
                if len(out) > max_body:
                    raise OSError("oversized HTTP response")
            body = bytes(out)
    finally:
        sock.close()
    return json.loads(body.decode("utf-8"))

CDP = "http://127.0.0.1:8080/json"

# EInstallMgrState values from the client's own JS (steamui, 2026-09).
STATE = {0: "none", 1: "setup", 2: "waiting for license", 3: "free license", 4: "CD key",
         5: "waiting for app info", 6: "password", 7: "config", 8: "EULA", 9: "creating apps",
         10: "reading media", 11: "change media", 12: "legacy CD keys", 13: "signup",
         14: "complete", 15: "failed", 16: "canceled"}
# States where Steam is waiting for someone to answer a dialog in the headset.
NEEDS_HEADSET = {3, 4, 6, 8, 11, 13}
BUSY = {1, 2, 5, 9, 10, 12}


class Fail(Exception):
    pass


class Page:
    """Minimal CDP-over-WebSocket client (text frames, no extensions)."""

    def __init__(self, title="SharedJSContext"):
        try:
            # CDP is a direct local endpoint. Avoid http.client/email/ssl and
            # urllib.request cold imports on every bounded SSH method call.
            pages = _http_get_json(CDP, timeout=5)
        except OSError as e:
            raise Fail(f"Steam's UI isn't answering on {CDP} ({e}); is Steam running?")
        if not isinstance(pages, list):
            raise Fail(f"Steam's UI returned an unexpected page list on {CDP}")
        url = next((p.get("webSocketDebuggerUrl") for p in pages
                    if isinstance(p, dict) and p.get("title") == title
                    and isinstance(p.get("webSocketDebuggerUrl"), str) and p.get("webSocketDebuggerUrl")), None)
        if not url:
            raise Fail(f"no {title} page; Steam may still be starting")
        ws_scheme, ws_netloc, host, ws_port, ws_path, ws_query = _split_url(url)
        port = ws_port or (443 if ws_scheme == "wss" else 80)
        ws_path = ws_path or "/"
        if ws_query:
            ws_path += "?" + ws_query
        if not host or not ws_netloc:
            raise Fail(f"invalid DevTools WebSocket URL for {title}")
        self.sock = socket.create_connection((host, port), timeout=30)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET {ws_path} HTTP/1.1\r\nHost: {ws_netloc}\r\nUpgrade: websocket\r\n"
                               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                               "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise Fail("DevTools closed the connection during the handshake")
                head += chunk
                if len(head) > 65536:
                    raise Fail("DevTools sent an oversized handshake header")
            head, self.buf = head.split(b"\r\n\r\n", 1)
            if b" 101 " not in head.split(b"\r\n")[0]:
                raise Fail("DevTools refused the WebSocket upgrade")
        except BaseException:
            self.close()
            raise
        self.next_id = 0

    def close(self):
        sock = getattr(self, "sock", None)
        if sock is not None:
            self.sock = None
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _send(self, text):
        data, mask = text.encode(), os.urandom(4)
        n = len(data)
        if n < 126:
            head = struct.pack(">BB", 0x81, 0x80 | n)
        elif n < 1 << 16:
            head = struct.pack(">BBH", 0x81, 0x80 | 126, n)
        else:
            head = struct.pack(">BBQ", 0x81, 0x80 | 127, n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _take(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise Fail("DevTools closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _recv(self):
        message = b""
        in_text = False
        while True:
            b0, b1 = self._take(2)
            opcode = b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            mask = self._take(4) if b1 & 0x80 else None
            payload = self._take(n)
            if mask is not None:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise Fail("DevTools closed the connection")
            if opcode == 0x1:
                message = payload
                in_text = True
                if b0 & 0x80:
                    return message.decode("utf-8", errors="replace")
            elif opcode == 0x0 and in_text:
                message += payload
                if b0 & 0x80:
                    return message.decode("utf-8", errors="replace")

    def eval(self, expr):
        """Evaluate JS (awaiting promises) and return its JSON-serialisable value."""
        self.next_id += 1
        self._send(json.dumps({"id": self.next_id, "method": "Runtime.evaluate", "params": {
            "expression": expr, "awaitPromise": True, "returnByValue": True}}))
        while True:
            try:
                msg = json.loads(self._recv())
            except ValueError as e:
                raise Fail(f"DevTools returned invalid JSON: {e}") from None
            if not isinstance(msg, dict) or msg.get("id") != self.next_id:
                continue  # events
            if "error" in msg:  # protocol error, e.g. the page is reloading
                err = msg["error"]
                raise Fail(f"DevTools: {err.get('message', err) if isinstance(err, dict) else err}")
            res = msg.get("result")
            if not isinstance(res, dict):
                return None
            if "exceptionDetails" in res:
                d = res["exceptionDetails"]
                if isinstance(d, dict):
                    exc = d.get("exception")
                    desc = exc.get("description") if isinstance(exc, dict) else None
                    raise Fail(desc or d.get("text") or "JS error")
                raise Fail(str(d) if d else "JS error")
            inner = res.get("result")
            return inner.get("value") if isinstance(inner, dict) else None


# steam_hw_compat_category_packed: 2 bits per device; the client reads the
# Frame's rating as `packed >> 8 & 3` (0 unknown, 1 unsupported, 2 playable, 3 verified).
OWNED_JS = r"""
(async () => {
  const country = await SteamClient.User.GetIPCountry().catch(() => null);
  const dl = new Map(downloadsStore.m_DownloadOverview || []).get("0") || null;
  const games = appStore.allApps.filter(a => a.app_type == 1).map(a => {
    const c = a.local_per_client_data || {};
    return { id: a.appid, name: a.display_name, sort: a.sort_as || a.display_name,
             installed: !!c.installed, status: c.display_status ?? null, pct: c.status_percentage ?? null,
             frame: (a.steam_hw_compat_category_packed >> 8) & 3, deck: a.steam_hw_compat_category_packed & 3,
             vr: !!a.vr_supported, vrOnly: !!a.vr_only, size: Number(a.size_on_disk || 0),
             minutes: a.minutes_playtime_forever || 0, lastPlayed: a.rt_last_time_played || 0 };
  });
  return { games, country, download: dl && dl.update_appid ? {
    appid: dl.update_appid, state: dl.update_state, paused: dl.paused, install: dl.update_is_install,
    percent: dl.overall_percent_complete, eta: dl.overall_estimated_time_remaining_sec,
    bps: dl.update_network_bytes_per_second } : null };
})()
"""

# Software has app_type 2, so utility ownership must not use OWNED_JS's games filter.
# Steam prices checked 2026-09-28: OVR Advanced Settings is paid on Steam too.
UTILITY_IDS = (1009850, 1173510, 1068820, 908520, 1494460)
FREE_UTILITIES = (1494460,)
UTILITIES_JS = """(() => {
  const apps = appStore.allApps;
  if (!apps || !apps.length) throw new Error("Steam library is not loaded; ownership is unknown");
  return [1009850,1173510,1068820,908520,1494460].map(id => {
    const a = apps.find(a => a.appid === id);
    return {id, owned: !!a, installed: !!a?.local_per_client_data?.installed,
            frame: a ? (a.steam_hw_compat_category_packed >> 8) & 3 : 0};
  });
})()"""


WIZARD_JS = """SteamClient.Installs.GetInstallManagerInfo().then(i => ({
  state: i?.eInstallState ?? 0, app: i?.currentAppID ?? 0, need: i?.nDiskSpaceRequired || 0,
  free: i?.nDiskSpaceAvailable || 0, error: i?.eAppError, detail: i?.errorDetail }))"""


def steam_url(url):
    """Hand a steam:// URL to the running client (the `steam` wrapper forwards it)."""
    import subprocess
    subprocess.Popen(["steam", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def owned():
    page = Page()
    try:
        return page.eval(OWNED_JS)
    finally:
        page.close()


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def install(appid):
    page = Page()
    try:
        if appid in UTILITY_IDS and appid not in FREE_UTILITIES:
            rows = page.eval(UTILITIES_JS)
            if not isinstance(rows, list) or not any(
                isinstance(r, dict) and r.get('id') == appid and r.get('owned') for r in rows
            ):
                raise Fail("This paid utility is not owned by the Frame account. No install or store action was taken.")
        app = page.eval(f"(a => a && {{name: a.display_name, installed: !!a.local_per_client_data?.installed}})"
                        f"(appStore.GetAppOverviewByAppID({appid}))")
        if not isinstance(app, dict):
            app = None
        if app and app.get("installed"):
            return {"state": "installed", "message": f"{app.get('name') or appid} is already installed"}
        name = app.get("name") if app and app.get("name") else str(appid)
        # The URL goes through Steam's own handler, which marks the install as
        # expected and skips the options dialog when there is one library folder
        # and enough space (verified 2026-09-25). A bare OpenInstallWizard doesn't.
        steam_url(f"steam://install/{appid}")
        w = None
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            time.sleep(0.4)
            w = page.eval(WIZARD_JS)
            if isinstance(w, dict) and w.get("app") == appid and w.get("state") not in BUSY:
                break
        if not isinstance(w, dict) or w.get("app") != appid:
            # Steam didn't open a wizard for this app in time, or another app's is open.
            if not app:
                return {"state": "unknown", "message": f"Asked Steam to install {appid}. It isn't in this account's "
                        "library, so Steam may be showing a store or license dialog in the headset"}
            other_app = w.get("app") if isinstance(w, dict) else None
            other = f" Another install dialog (app {other_app}) is open in the headset." if other_app else ""
            return {"state": "unknown", "message": f"Asked Steam to install {name}, but it didn't start within 12 s.{other}"}
        s = w.get("state", 0)
        need, free = _num(w.get("need")), _num(w.get("free"))
        # Steam stops at the options dialog when it wants to show a compatibility
        # note or the disk settings. Accept its defaults (the default library
        # folder) when the game fits, as the headset's own Install button does.
        if s == 7 and 0 < need < free:
            page.eval("SteamClient.Installs.ContinueInstall()")
            time.sleep(1.5)
            w2 = page.eval(WIZARD_JS)
            if isinstance(w2, dict):
                w = w2
                need, free = _num(w.get("need")), _num(w.get("free"))
            state_after = w.get("state", 0)
            s = 14 if state_after in (0, 14) else state_after
        label = STATE.get(s, str(s))
        if s == 14:
            return {"state": "downloading", "message": f"{name} is queued to download on the Frame"}
        if s == 7:
            return {"state": "headset", "message": f"Steam is showing install options for {name} in the headset "
                    f"(needs {need / 1e9:.1f} GB, {free / 1e9:.0f} GB free)"}
        if s in NEEDS_HEADSET:
            return {"state": "headset", "message": f"Steam needs you to accept the {label} for {name} in the headset"}
        if s == 15:
            raise Fail(f"Steam couldn't install {name}: {w.get('detail') or 'error ' + str(w.get('error'))}")
        if not app:
            return {"state": "unknown", "message": f"Asked Steam to install {appid}. It isn't in this account's "
                    "library, so Steam may be showing a store or license dialog in the headset"}
        return {"state": label, "message": f"Asked Steam to install {name} (wizard: {label})"}
    finally:
        page.close()


def store(appid):
    steam_url(f"steam://store/{appid}")
    return {"message": "Opened the store page in the headset"}


def main():
    try:
        cmd = sys.argv[1] if len(sys.argv) > 1 else ""
        if cmd == "owned":
            out = owned()
        elif cmd == "utilities":
            page = Page()
            try:
                out = {"utilities": page.eval(UTILITIES_JS)}
            finally:
                page.close()
        elif (cmd in ("install", "store") and len(sys.argv) == 3
              and sys.argv[2].isascii() and sys.argv[2].isdigit() and int(sys.argv[2]) > 0):
            out = (install if cmd == "install" else store)(int(sys.argv[2]))
        else:
            raise Fail("usage: owned | install APPID | store APPID")
    except (Fail, OSError) as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)
    except Exception as e:  # keep the one-JSON-object contract for the server
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        sys.exit(1)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
