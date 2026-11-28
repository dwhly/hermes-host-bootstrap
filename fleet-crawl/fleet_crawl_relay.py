#!/usr/bin/env python3
"""fleet-crawl relay — the fleet's shared crawl/search service (a "fleet common service"), boss-hosted.

Fleet nodes call this instead of a crawl vendor and hold NO vendor key. The relay forwards the vendor-compatible
REST API (today: Firecrawl's /v1 and /v2 paths) to FLEETCRAWL_UPSTREAM and adds the fleet key itself, so swapping
vendors later is a change here (upstream + key, or a translation layer), never on the nodes, which only know
FLEETCRAWL_API_URL.

Environment (systemd EnvironmentFile=/etc/fleet-crawl/fleet-crawl.conf and /etc/fleet-crawl/secrets.env):
  FLEETCRAWL_UPSTREAM      https://api.firecrawl.dev         (the ONLY vendor-specific setting)
  FLEETCRAWL_UPSTREAM_KEY  upstream API key                  (secrets.env, root 0600, rendered from 1Password)
  FLEETCRAWL_LISTEN        127.0.0.1:3991                    (published tailnet-only via `tailscale serve`)
  FLEETCRAWL_LOG           /var/log/fleet-crawl/requests.tsv (per request: time node method path status bytes ms)
Wiki: components/fleet-crawl.md
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0"
ALLOWED_PREFIXES = ("/v1/", "/v2/")
MAX_BODY = 4 * 1024 * 1024
UPSTREAM_TIMEOUT = 180


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow upstream redirects: following would re-send the fleet key to the redirect target (another
    origin, or a non-API path the path guard never saw). A 3xx is returned to the caller as-is instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class NodeNames:
    """Tailnet IP -> fleet host name (first DNS label, e.g. h-mini2), refreshed at most every 10 minutes."""

    def __init__(self, status_fn=None, ttl=600):
        self._status_fn = status_fn or self._tailscale_status
        self._ttl, self._at, self._map = ttl, 0.0, {}
        self._lock = threading.Lock()

    @staticmethod
    def _tailscale_status():
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        return json.loads(out)

    def name(self, ip):
        with self._lock:
            if time.time() - self._at > self._ttl:
                try:
                    st = self._status_fn()
                    peers = list((st.get("Peer") or {}).values()) + [st.get("Self") or {}]
                    self._map = {a: ((p.get("DNSName") or "").split(".")[0] or p.get("HostName") or "?")
                                 for p in peers for a in (p.get("TailscaleIPs") or [])}
                except Exception:  # keep the previous map; naming must never break relaying
                    pass
                self._at = time.time()
            return self._map.get(ip, ip or "?")


def safe_token(s, limit=40, extra=""):
    """ASCII-only token for headers and the TSV log (no tabs/newlines/unicode)."""
    ok = "-_.:" + extra
    return "".join(c if c.isascii() and (c.isalnum() or c in ok) else "_" for c in str(s))[:limit] or "?"


def make_handler(upstream, key, log_path, names):
    upstream = upstream.rstrip("/")

    def log_line(*cols):
        try:
            with open(log_path, "a") as f:
                f.write("\t".join(str(c) for c in cols) + "\n")
        except OSError:
            pass

    class Relay(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"fleet-crawl/{VERSION}"
        sys_version = ""

        def log_message(self, *a):  # our own TSV log instead of stderr noise
            pass

        def _send(self, code, body, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _relay(self):
            t0 = time.time()
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            node = safe_token(names.name(ip))
            path = self.path
            route = safe_token(path.split("?")[0], 120, extra="/")
            # Early answers leave any request body unread: close the connection so leftover bytes can never be
            # parsed as the next request on a reused HTTP/1.1 connection.
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                log_line(time.strftime("%F %T"), node, self.command, route, 411, 0, 0)
                return self._send(411, b'{"error":"fleet-crawl: Content-Length required (no chunked bodies)"}')
            if path.split("?")[0] in ("/healthz", "/fleet/healthz"):
                if self.headers.get("Content-Length") not in (None, "0"):
                    self.close_connection = True
                return self._send(200, json.dumps({"ok": True, "service": "fleet-crawl", "version": VERSION}).encode())
            raw = path.split("?")[0]
            if not path.startswith(ALLOWED_PREFIXES) or ".." in raw or "%2e" in raw.lower() or "\\" in raw:
                self.close_connection = True
                log_line(time.strftime("%F %T"), node, self.command, route, 404, 0, 0)
                return self._send(404, b'{"error":"fleet-crawl: unsupported path"}')
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self.close_connection = True
                return self._send(400, b'{"error":"fleet-crawl: bad Content-Length"}')
            if n < 0 or n > MAX_BODY:
                self.close_connection = True
                log_line(time.strftime("%F %T"), node, self.command, route, 413, 0, 0)
                return self._send(413, b'{"error":"fleet-crawl: request too large"}')
            body = self.rfile.read(n) if n else None
            req = urllib.request.Request(upstream + path, data=body, method=self.command)
            req.add_header("Authorization", f"Bearer {key}")  # the caller's Authorization is never forwarded
            req.add_header("Content-Type", self.headers.get("Content-Type") or "application/json")
            req.add_header("User-Agent", f"fleet-crawl/{VERSION} (node={node})")
            try:
                with _OPENER.open(req, timeout=UPSTREAM_TIMEOUT) as r:
                    code, data, ctype = r.status, r.read(), r.headers.get("Content-Type", "application/json")
            except urllib.error.HTTPError as e:
                code, data, ctype = e.code, e.read(), e.headers.get("Content-Type", "application/json")
            except Exception as e:
                print(f"fleet-crawl: upstream error for {node}: {type(e).__name__}", file=sys.stderr, flush=True)
                code, ctype = 502, "application/json"
                data = json.dumps({"error": f"fleet-crawl upstream: {type(e).__name__}"}).encode()
            log_line(time.strftime("%F %T"), node, self.command, route, code, len(data), int((time.time() - t0) * 1000))
            self._send(code, data, ctype)

        do_GET = do_POST = do_DELETE = _relay

    return Relay


def build_server(env, names=None):
    upstream = env.get("FLEETCRAWL_UPSTREAM", "").strip()
    key = env.get("FLEETCRAWL_UPSTREAM_KEY", "").strip()
    if not upstream.startswith("https://") and not upstream.startswith("http://127.0.0.1"):
        raise SystemExit("fleet-crawl: FLEETCRAWL_UPSTREAM must be https:// (or a local test upstream)")
    if not key:
        raise SystemExit("fleet-crawl: FLEETCRAWL_UPSTREAM_KEY is empty (render /etc/fleet-crawl/secrets.env)")
    host, _, port = env.get("FLEETCRAWL_LISTEN", "127.0.0.1:3991").rpartition(":")
    log_path = env.get("FLEETCRAWL_LOG", "/var/log/fleet-crawl/requests.tsv")
    srv = ThreadingHTTPServer((host or "127.0.0.1", int(port)), make_handler(upstream, key, log_path, names or NodeNames()))
    srv.daemon_threads = True
    return srv


def main():
    env = dict(os.environ)
    srv = build_server(env)
    os.environ.pop("FLEETCRAWL_UPSTREAM_KEY", None)
    print(f"fleet-crawl {VERSION} listening on {srv.server_address[0]}:{srv.server_address[1]}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
