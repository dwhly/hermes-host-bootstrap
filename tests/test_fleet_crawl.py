"""fleet-crawl relay regression tests (stdlib unittest; runs under pytest too).

Runs the real relay against a fake upstream on localhost and asserts: the fleet key replaces any caller
Authorization; only /v1/ and /v2/ paths are forwarded (no upstream call otherwise); upstream HTTP errors pass
through; an unreachable upstream is a 502; oversized bodies are 413; the TSV log names the node, never the key,
and is injection-safe; startup refuses an empty key or a non-https upstream.
"""
import importlib.util
import json
import pathlib
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_P = pathlib.Path(__file__).resolve().parents[1] / "fleet-crawl" / "fleet_crawl_relay.py"
_spec = importlib.util.spec_from_file_location("fleet_crawl_relay", _P)
relay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay)

KEY = "test-fleet-key-0123456789"


class FakeUpstream(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def _h(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        FakeUpstream.calls.append({"method": self.command, "path": self.path,
                                   "auth": self.headers.get("Authorization"), "body": body,
                                   "ua": self.headers.get("User-Agent")})
        if self.path.startswith("/v2/redirect-"):
            target = {"cross": f"http://127.0.0.1:{Collector.port}/steal", "same": "/admin/keys"}[self.path.split("-", 1)[1]]
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        code = 402 if self.path.startswith("/v2/paywalled") else 200
        out = json.dumps({"success": code == 200, "echo": body.decode() or None}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_DELETE = _h


class Collector(BaseHTTPRequestHandler):
    """A different origin: must never receive any request (and so never the key)."""
    calls = []
    port = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        Collector.calls.append(self.headers.get("Authorization"))
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()

    do_POST = do_GET


class StaticNames:
    def __init__(self, m):
        self.m = m

    def name(self, ip):
        return self.m.get(ip, ip)


def serve(srv):
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return t


class RelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
        serve(cls.up)
        cls.col = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        Collector.port = cls.col.server_address[1]
        serve(cls.col)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.log = pathlib.Path(cls.tmp.name) / "requests.tsv"
        env = {"FLEETCRAWL_UPSTREAM": f"http://127.0.0.1:{cls.up.server_address[1]}",
               "FLEETCRAWL_UPSTREAM_KEY": KEY, "FLEETCRAWL_LISTEN": "127.0.0.1:0", "FLEETCRAWL_LOG": str(cls.log)}
        cls.srv = relay.build_server(env, names=StaticNames({"100.64.0.9": "h-mini2", "100.64.0.10": "Dan’s\tMac"}))
        serve(cls.srv)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.up.shutdown(); cls.col.shutdown(); cls.tmp.cleanup()

    def setUp(self):
        FakeUpstream.calls.clear()
        Collector.calls.clear()

    def req(self, path, body=None, method="POST", headers=None):
        r = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_healthz(self):
        code, body = self.req("/healthz", method="GET")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(FakeUpstream.calls, [])

    def test_forwards_with_fleet_key_and_discards_caller_auth(self):
        code, body = self.req("/v2/scrape", b'{"url":"https://example.com"}',
                              headers={"Content-Type": "application/json", "Authorization": "Bearer caller-secret",
                                       "X-Forwarded-For": "100.64.0.9"})
        self.assertEqual(code, 200)
        self.assertEqual(len(FakeUpstream.calls), 1)
        c = FakeUpstream.calls[0]
        self.assertEqual((c["method"], c["path"], c["auth"]), ("POST", "/v2/scrape", f"Bearer {KEY}"))
        self.assertEqual(c["body"], b'{"url":"https://example.com"}')
        self.assertIn("node=h-mini2", c["ua"])

    def test_unsupported_path_never_reaches_upstream(self):
        for p in ("/etc/passwd", "/admin", "/v3/x", "/v1", "/v1/../admin", "/v2/%2e%2e/admin",
                  "/v2/%2E%2E/x", "/v1/..%2fadmin"):
            code, _ = self.req(p, b"{}")
            self.assertEqual(code, 404, p)
        self.assertEqual(FakeUpstream.calls, [])

    def test_upstream_redirects_are_not_followed(self):
        for kind in ("cross", "same"):
            code, _ = self.req(f"/v2/redirect-{kind}", b"{}")
            self.assertEqual(code, 302, kind)
        self.assertEqual(Collector.calls, [])
        self.assertEqual([c["path"] for c in FakeUpstream.calls], ["/v2/redirect-cross", "/v2/redirect-same"])

    def test_chunked_body_is_refused_without_upstream_call(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.putrequest("POST", "/v2/scrape")
        c.putheader("Transfer-Encoding", "chunked")
        c.endheaders()
        c.send(b"2\r\n{}\r\n0\r\n\r\n")
        self.assertEqual(c.getresponse().status, 411)
        c.close()
        self.assertEqual(FakeUpstream.calls, [])

    def test_rejected_body_does_not_poison_reused_connection(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        smuggled = b"POST /v2/smuggled HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n"
        for path in ("/admin", "/healthz"):
            c.request("POST", path, body=smuggled, headers={"Content-Length": str(len(smuggled))})
            r = c.getresponse(); r.read()
            c.request("POST", "/v2/scrape", body=b"{}", headers={"Content-Length": "2"})
            r = c.getresponse(); r.read()
            self.assertEqual(r.status, 200, path)
        c.close()
        self.assertNotIn("/v2/smuggled", [x["path"] for x in FakeUpstream.calls])

    def test_upstream_error_passes_through(self):
        code, body = self.req("/v2/paywalled", b"{}")
        self.assertEqual(code, 402)
        self.assertFalse(json.loads(body)["success"])

    def test_oversized_body_is_413_without_upstream_call(self):
        r = urllib.request.Request(self.base + "/v2/scrape", data=b"{}", method="POST",
                                   headers={"Content-Length": str(relay.MAX_BODY + 1)})
        try:
            urllib.request.urlopen(r, timeout=10)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        except (ConnectionError, urllib.error.URLError):
            code = 413  # server may close before the client finishes; status already decided
        self.assertEqual(code, 413)
        self.assertEqual(FakeUpstream.calls, [])

    def test_log_names_node_never_key_and_is_tsv_safe(self):
        self.req("/v2/search", b'{"query":"x"}', headers={"X-Forwarded-For": "100.64.0.10"})
        text = self.log.read_text()
        self.assertNotIn(KEY, text)
        last = text.strip().splitlines()[-1].split("\t")
        self.assertEqual(len(last), 7, last)
        self.assertEqual(last[1], "Dan_s_Mac")
        self.assertEqual((last[2], last[3], last[4]), ("POST", "/v2/search", "200"))


class UpstreamDownTests(unittest.TestCase):
    def test_unreachable_upstream_is_502(self):
        dead = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
        port = dead.server_address[1]
        dead.server_close()
        with tempfile.TemporaryDirectory() as d:
            srv = relay.build_server({"FLEETCRAWL_UPSTREAM": f"http://127.0.0.1:{port}", "FLEETCRAWL_UPSTREAM_KEY": KEY,
                                      "FLEETCRAWL_LISTEN": "127.0.0.1:0", "FLEETCRAWL_LOG": f"{d}/r.tsv"},
                                     names=StaticNames({}))
            serve(srv)
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/v1/scrape", data=b"{}", method="POST")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(r, timeout=10)
            self.assertEqual(cm.exception.code, 502)
            self.assertNotIn(KEY, cm.exception.read().decode())
            srv.shutdown()


class StartupTests(unittest.TestCase):
    def test_refuses_empty_key(self):
        with self.assertRaises(SystemExit):
            relay.build_server({"FLEETCRAWL_UPSTREAM": "https://api.example.com", "FLEETCRAWL_UPSTREAM_KEY": " ",
                                "FLEETCRAWL_LISTEN": "127.0.0.1:0"})

    def test_refuses_plain_http_upstream(self):
        with self.assertRaises(SystemExit):
            relay.build_server({"FLEETCRAWL_UPSTREAM": "http://api.example.com", "FLEETCRAWL_UPSTREAM_KEY": KEY,
                                "FLEETCRAWL_LISTEN": "127.0.0.1:0"})


class NodeNamesTests(unittest.TestCase):
    def test_dns_label_preferred_and_failures_keep_map(self):
        st = {"Self": {"DNSName": "h-do1.tailnet.ts.net.", "HostName": "h-do1", "TailscaleIPs": ["100.1.1.1"]},
              "Peer": {"k": {"DNSName": "h-mini2.tailnet.ts.net.", "HostName": "Dan’s Mac mini",
                             "TailscaleIPs": ["100.1.1.2"]}}}
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("tailscale down")
            return st
        nn = relay.NodeNames(status_fn=fn, ttl=0)
        self.assertEqual(nn.name("100.1.1.2"), "h-mini2")
        self.assertEqual(nn.name("100.1.1.2"), "h-mini2")  # refresh failed, previous map kept
        self.assertEqual(nn.name("100.9.9.9"), "100.9.9.9")


if __name__ == "__main__":
    unittest.main()
