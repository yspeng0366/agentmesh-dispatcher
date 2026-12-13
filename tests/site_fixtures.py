#!/usr/bin/env python3
"""Local test websites for SiteRescue tests (no external network needed).

start_sites(tmpdir) starts, on 127.0.0.1:
  http   - plain HTTP: /  (200 "Welcome to Demo Shop"), /api (500), /gateway (502), /maint (503),
           /missing (404), /old (301 -> /), /loop (302 -> /loop), /flaky (200 or 502, toggled via
           /__control?flaky=down|up), /slow (sleeps 2 s)
  https  - same routes over TLS with a valid certificate for localhost/127.0.0.1 signed by a throwaway test CA
  expired- same routes over TLS with an EXPIRED certificate (same CA)
plus `closed` - a port with nothing listening (connection refused).
Certificates are generated at runtime with the openssl CLI into tmpdir and never committed.
Point the agent at the CA with TLS_CA_FILE=<ca path>."""
import os, socket, ssl, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"flaky": "up"}
PAGE = b"<html><head><title>Demo Shop</title></head><body><h1>Welcome to Demo Shop</h1><p>Open 24/7.</p></body></html>"


class Site(BaseHTTPRequestHandler):
    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Server", "demo-nginx/1.0")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p.startswith("/__control"):
            if "flaky=down" in self.path:
                STATE["flaky"] = "down"
            elif "flaky=up" in self.path:
                STATE["flaky"] = "up"
            return self._send(200, f"flaky={STATE['flaky']}".encode())
        if p in ("/", "/index.html"):
            return self._send(200, PAGE)
        if p == "/api":
            return self._send(500, b"<title>500 Internal Server Error</title>Traceback: KeyError 'DATABASE_URL'")
        if p == "/gateway":
            return self._send(502, b"<html><title>502 Bad Gateway</title><center>nginx</center></html>")
        if p == "/maint":
            return self._send(503, b"<title>Maintenance</title>Back soon")
        if p == "/missing":
            return self._send(404, b"<title>Not found</title>")
        if p == "/old":
            return self._send(301, b"", {"Location": "/"})
        if p == "/loop":
            return self._send(302, b"", {"Location": "/loop"})
        if p == "/flaky":
            return self._send(200, PAGE) if STATE["flaky"] == "up" else self._send(502, b"<title>502 Bad Gateway</title>")
        if p == "/slow":
            time.sleep(2)
            return self._send(200, PAGE)
        if p == "/parked":
            return self._send(200, b"<title>Domain for sale</title>This domain may be for sale")
        return self._send(404, b"not found")

    def log_message(self, *a):
        pass


def _run(cmd):
    subprocess.run(cmd, check=True, capture_output=True)


def make_certs(d):
    ca_key, ca = os.path.join(d, "ca.key"), os.path.join(d, "ca.pem")
    _run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", ca_key, "-out", ca, "-days", "2",
          "-subj", "/CN=SiteRescue Test CA/O=SiteRescue Test CA"])
    ext = os.path.join(d, "ext.cnf")
    open(ext, "w").write("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\n")
    out = {"ca": ca}
    for name, dates in (("valid", ["-days", "60"]), ("expired", ["-not_before", "20250101000000Z", "-not_after", "20250201000000Z"])):
        key, csr, crt = (os.path.join(d, f"{name}.{x}") for x in ("key", "csr", "pem"))
        _run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", csr, "-subj", "/CN=localhost"])
        _run(["openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial", "-out", crt,
              "-extfile", ext] + dates)
        out[name] = (crt, key)
    return out


def _serve(certkey=None):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    srv.handle_error = lambda *a: None  # clients that abort the TLS handshake (expired cert) are expected
    if certkey:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*certkey)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start_sites(tmpdir):
    certs = make_certs(tmpdir)
    http_srv, https_srv, exp_srv = _serve(), _serve(certs["valid"]), _serve(certs["expired"])
    return {"ca": certs["ca"], "http": f"http://127.0.0.1:{http_srv.server_address[1]}",
            "https": f"https://localhost:{https_srv.server_address[1]}",
            "expired": f"https://localhost:{exp_srv.server_address[1]}",
            "closed": f"http://127.0.0.1:{closed_port()}", "servers": [http_srv, https_srv, exp_srv]}


if __name__ == "__main__":  # manual: python tests/site_fixtures.py
    import tempfile
    s = start_sites(tempfile.mkdtemp())
    print({k: v for k, v in s.items() if k != "servers"})
    while True:
        time.sleep(3600)
