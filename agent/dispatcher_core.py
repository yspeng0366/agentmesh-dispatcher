"""
AgentMesh SiteRescue - core engine (pure Python stdlib, no uAgents import).

A website incident responder for small site owners and indie devs. In ASI:One the user says
"my site example.com is down" or "check https://foo.com". The engine plans and runs real checks
(DNS, HTTP status / timing / redirects, TLS certificate, content keyword, optional second opinion from
another agent, optional remote check from an AgentMesh hub worker), diagnoses the likely cause in plain
language with suggested fixes, drafts a status-page / alert message, and only sends an alert after the
user explicitly confirms in chat. It can also watch a URL every N minutes and alert on changes.

The uAgents glue (dispatcher.py) and the single-file Agentverse Hosted build (build_hosted.py ->
hosted/agent.py) both drive this engine. All state lives in a key/value store (ctx.storage on uAgents)
as JSON, so the engine works the same in a long-running mailbox agent and in a Hosted Agent whose
globals are reset between calls.

Engine entry points return an *outbox*: a list of messages the glue must send.
    {"to": addr, "kind": "user", "text": str, "card": dict|None, "end": bool}
    {"to": addr, "kind": "agent", "text": str}
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:  # raw sockets / TLS may be restricted on a hosted runtime: every use below degrades gracefully
    import socket
except Exception:  # pragma: no cover
    socket = None
try:
    import ssl
except Exception:  # pragma: no cover
    ssl = None

VERSION = "2.0.0"
AGENT_NAME = "AgentMesh SiteRescue"

TOOLS = {
    "dns_lookup": "Resolve the site's hostname (system resolver, DNS-over-HTTPS fallback).",
    "http_check": "Request the URL: status code, response time, redirect chain, page title, optional keyword check.",
    "tls_check": "Open a TLS connection: certificate validity, issuer and days until expiry.",
    "remote_check": "Run the same check from an AgentMesh hub worker (a second vantage point). Needs MESH_HUB.",
    "shell": "Run an allow-listed command (e.g. ping) on an AgentMesh hub worker. Never runs inside the agent.",
    "ask_agent": "Send the findings to another uAgent / Agentverse agent (args.address) for a second opinion.",
    "diagnose": "Turn the findings into a plain-language diagnosis, suggested fixes and a draft status message.",
    "send_alert": "OUTBOUND: send the drafted alert (args.to, args.subject, args.body). Always needs user confirmation.",
    "payment": "PAYMENT: pay someone (args.amount, args.currency, args.payee). Always needs user confirmation.",
}
GATED_TOOLS = {"payment": "payment", "send_alert": "outbound"}
PAY_WORDS = re.compile(r"\b(pay|paying|payment|purchase|buy|tip|donate|checkout|refund|wire)\b", re.I)
MONEY = re.compile(r"(?:(?P<cur1>\$|usd|usdc|fet|eur|€)\s*(?P<amt1>\d+(?:\.\d+)?))|(?:(?P<amt2>\d+(?:\.\d+)?)\s*(?P<cur2>usd|usdc|fet|eur|dollars?|euros?|\$))", re.I)
SHELL_OUT = re.compile(r"\b(curl|wget|sendmail|mail|ssh|scp|rsync|nc)\b")
URL = re.compile(r"https?://[^\s'\"<>),;]+", re.I)
ADDR = re.compile(r"\bagent1q[0-9a-z]{40,}\b")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
HOSTPORT = re.compile(r"(?<![\w.@/-])((?:localhost|\d{1,3}(?:\.\d{1,3}){3}|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24})(?::\d{2,5})?(?:/[^\s'\"<>),;]*)?)", re.I)
NOT_TLD = {"py", "js", "ts", "json", "txt", "html", "htm", "php", "css", "png", "jpg", "jpeg", "gif", "yml", "yaml",
           "log", "md", "csv", "pdf", "zip", "exe", "sh"}
WATCH_WORDS = re.compile(r"\b(watch|monitor|keep an eye on|keep checking|check (?:it )?every)\b", re.I)
EVERY = re.compile(r"\bevery\s+(\d+)?\s*(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?)\b", re.I)
ALERT_WORDS = re.compile(r"\b(alert|notify|email|e-mail|mail|tell|warn|page|send|let\s+\w+\s+know)\b", re.I)
KEYWORD = re.compile(r"(?:keyword|contains?|containing|look(?:ing)? for|expect(?:ing)?|should (?:say|show|contain)|with the text|text)\s*[:=]?\s*[\"“'‘]([^\"”'’]{1,80})[\"”'’]", re.I)
QUOTED = re.compile(r"[\"“]([^\"”]{1,80})[\"”]")
REMOTE_WORDS = re.compile(r"\b(remote|worker|from (?:another|a second|outside)|second location|vantage)\b", re.I)
YES = re.compile(r"\b(confirm(ed)?|approve[d]?|yes|yep|ok(ay)?|go ahead|proceed|do it|send it)\b", re.I)
NO = re.compile(r"\b(cancel(led)?|reject(ed)?|deny|denied|no|stop|abort|don'?t)\b", re.I)

MAX_SITES = 3
MAX_WATCHES_PER_USER = 5
MAX_WATCHES_TOTAL = 200
WATCHES_PER_TICK = 3


def cfg(name, default=""):
    return os.environ.get(name, default)


def now():
    return time.time()


def watch_min_seconds():
    return 300.0 * watch_scale()


def watch_scale():
    """Test-only time scale for watches (WATCH_TIME_SCALE=0.01 turns 5 minutes into 3 s). Default 1."""
    try:
        return max(0.001, float(cfg("WATCH_TIME_SCALE", "1")))
    except ValueError:
        return 1.0


# ----------------------------------------------------------------------------- HTTP helpers
def http_json(method, url, body=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", "User-Agent": f"agentmesh-siterescue/{VERSION}"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def with_retries(fn, attempts=3, base=0.5):
    """Retry transient network failures (connection errors, 5xx) with exponential backoff."""
    last = None
    for i in range(attempts):
        try:
            code, out = fn()
            if code < 500:
                return code, out
            last = RuntimeError(f"HTTP {code}: {out}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = e
        time.sleep(base * (2 ** i))
    raise RuntimeError(f"gave up after {attempts} attempts: {last}")


class Hub:
    """Minimal AgentMesh hub client (dispatch identity + optional separate approver identity)."""

    def __init__(self, url=None, token=None, approver=None):
        self.url = (url if url is not None else cfg("MESH_HUB")).rstrip("/")
        self.token = token if token is not None else cfg("MESH_TOKEN")
        self.approver = approver if approver is not None else cfg("MESH_APPROVER_TOKEN")

    @property
    def enabled(self):
        return bool(self.url and self.token)

    def _call(self, method, path, body=None, token=None):
        return with_retries(lambda: http_json(method, self.url + path, body,
                                              {"Authorization": f"Bearer {token or self.token}"}))

    def dispatch(self, title, kind, payload, caps, idem):
        code, out = self._call("POST", "/v1/tasks", {"title": title, "kind": kind, "payload": payload,
                                                      "required_caps": caps, "idempotency_key": idem,
                                                      "max_attempts": 2})
        if code not in (200, 201):
            raise RuntimeError(f"hub refused dispatch ({code}): {out.get('error')}")
        return out["task"]

    def status(self, tid):
        code, out = self._call("GET", f"/v1/tasks/{tid}")
        if code != 200:
            raise RuntimeError(f"hub status {code}: {out.get('error')}")
        return out["task"]

    def approve(self, tid, evidence):
        if not self.approver:
            return False
        code, out = self._call("POST", f"/v1/tasks/{tid}/approve", {"evidence": evidence}, token=self.approver)
        return code == 200 and out.get("ok")

    def cancel(self, tid):
        try:
            self._call("POST", f"/v1/tasks/{tid}/cancel")
        except Exception:
            pass


# ----------------------------------------------------------------------------- site checks (stdlib only)
def _tls_context():
    if ssl is None:
        return None
    ca = cfg("TLS_CA_FILE")  # test-only: trust a local CA in addition to nothing else
    return ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()


def _classify(exc):
    """Map a network exception to (error_kind, human detail)."""
    r = exc.reason if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException) else exc
    txt = str(r)
    if ssl is not None and isinstance(r, getattr(ssl, "SSLCertVerificationError", ())):
        vm = (getattr(r, "verify_message", "") or txt).lower()
        if "expired" in vm:
            return "cert_expired", vm
        if "hostname" in vm or "ip address mismatch" in vm or "doesn't match" in vm:
            return "cert_hostname", vm
        if "self-signed" in vm or "self signed" in vm:
            return "cert_self_signed", vm
        return "cert_untrusted", vm
    if ssl is not None and isinstance(r, ssl.SSLError):
        return "tls_error", txt
    if socket is not None and isinstance(r, socket.gaierror):
        return "dns", txt
    if isinstance(r, ConnectionRefusedError) or "refused" in txt.lower():
        return "refused", txt
    if isinstance(r, (TimeoutError,)) or (socket is not None and isinstance(r, socket.timeout)) or "timed out" in txt.lower():
        return "timeout", txt
    if isinstance(r, ConnectionResetError) or "reset" in txt.lower():
        return "reset", txt
    if "name or service not known" in txt.lower() or "nodename nor servname" in txt.lower() or "getaddrinfo" in txt.lower():
        return "dns", txt
    return "network", txt


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_check(url, keyword=None, timeout=None, max_redirects=5):
    """Real HTTP check: follows redirects by hand so the chain is visible; measures total time."""
    timeout = float(timeout or cfg("HTTP_TIMEOUT", "10"))
    handlers = [_NoRedirect()]
    ctx = _tls_context()
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    res = {"url": url, "final_url": url, "status": None, "ms": None, "redirects": [], "title": "", "bytes": 0,
           "keyword": keyword or None, "keyword_found": None, "server": None, "error_kind": None, "error": None,
           "ran_on": "agent"}
    t0 = time.time()
    cur = url
    try:
        for _ in range(max_redirects + 1):
            req = urllib.request.Request(cur, headers={"User-Agent": f"agentmesh-siterescue/{VERSION}",
                                                       "Accept": "text/html,*/*;q=0.8"})
            try:
                r = opener.open(req, timeout=timeout)
                status, headers, body = r.status, r.headers, r.read(500_000)
                r.close()
            except urllib.error.HTTPError as e:
                status, headers = e.code, e.headers
                try:
                    body = e.read(200_000)
                except Exception:
                    body = b""
            if status in (301, 302, 303, 307, 308) and headers.get("Location"):
                nxt = urllib.parse.urljoin(cur, headers["Location"])
                res["redirects"].append({"status": status, "from": cur, "to": nxt})
                if nxt in [x["from"] for x in res["redirects"]]:
                    res.update(error_kind="redirect_loop", error=f"redirect loop at {nxt}")
                    break
                cur = nxt
                continue
            res.update(status=status, final_url=cur, bytes=len(body), server=headers.get("Server"))
            text = body.decode("utf-8", "replace")
            m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            res["title"] = re.sub(r"\s+", " ", m.group(1)).strip()[:120] if m else ""
            if keyword:
                plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))
                res["keyword_found"] = keyword.lower() in plain.lower()
            break
        else:
            res.update(error_kind="too_many_redirects", error=f"more than {max_redirects} redirects")
    except Exception as e:
        kind, detail = _classify(e)
        res.update(error_kind=kind, error=detail[:200])
    res["ms"] = int((time.time() - t0) * 1000)
    return res


def _is_ip(host):
    return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host or "")) or ":" in (host or "")


def dns_lookup(host):
    res = {"host": host, "ok": None, "addresses": [], "via": None, "error_kind": None, "error": None, "ran_on": "agent"}
    if not host:
        res.update(ok=False, error_kind="dns", error="no hostname")
        return res
    if _is_ip(host):
        res.update(ok=True, addresses=[host], via="literal IP (no DNS needed)")
        return res
    try:
        if socket is None:
            raise RuntimeError("socket module unavailable")
        infos = socket.getaddrinfo(host, None)
        addrs = []
        for i in infos:
            a = i[4][0]
            if a not in addrs:
                addrs.append(a)
        res.update(ok=True, addresses=addrs[:6], via="system resolver")
        return res
    except Exception as e:
        if socket is not None and isinstance(e, socket.gaierror):
            transient = getattr(e, "errno", None) in (getattr(socket, "EAI_AGAIN", -3),)
            res.update(ok=False, via="system resolver", error_kind="dns_temp" if transient else "dns",
                       error=str(e)[:160])
            return res
        sys_err = f"{type(e).__name__}: {e}"
    # runtime blocked the resolver -> DNS-over-HTTPS over plain urllib
    doh = cfg("DOH_URL", "https://dns.google/resolve")
    try:
        code, out = http_json("GET", f"{doh}?name={urllib.parse.quote(host)}&type=A", timeout=8)
        if code == 200 and out.get("Status") == 0:
            addrs = [a["data"] for a in out.get("Answer", []) if a.get("type") in (1, 28)]
            res.update(ok=bool(addrs), addresses=addrs[:6], via="DNS-over-HTTPS (resolver restricted here)",
                       error_kind=None if addrs else "dns", error=None if addrs else "no A records")
        elif code == 200 and out.get("Status") == 3:
            res.update(ok=False, via="DNS-over-HTTPS", error_kind="dns", error="NXDOMAIN (domain does not exist)")
        else:
            res.update(ok=None, via="DNS-over-HTTPS", error_kind="dns_unknown", error=f"DoH answered {code}")
    except Exception as e2:
        res.update(ok=None, via="unavailable", error_kind="skipped",
                   error=f"resolver restricted ({sys_err[:80]}); DoH failed ({str(e2)[:80]})")
    return res


def tls_check(host, port=443, timeout=None):
    timeout = float(timeout or cfg("HTTP_TIMEOUT", "10"))
    res = {"host": host, "port": port, "ok": None, "days_left": None, "not_after": None, "issuer": None,
           "subject": None, "version": None, "error_kind": None, "error": None, "ran_on": "agent"}
    try:
        if socket is None or ssl is None:
            raise RuntimeError("socket/ssl unavailable")
        ctx = _tls_context()
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as s:
                cert = s.getpeercert()
                res["version"] = s.version()
        exp = ssl.cert_time_to_seconds(cert["notAfter"])
        res.update(ok=True, not_after=time.strftime("%Y-%m-%d", time.gmtime(exp)),
                   days_left=int((exp - time.time()) // 86400),
                   issuer=dict(x[0] for x in cert.get("issuer", ())).get("organizationName")
                   or dict(x[0] for x in cert.get("issuer", ())).get("commonName"),
                   subject=dict(x[0] for x in cert.get("subject", ())).get("commonName"))
    except Exception as e:
        kind, detail = _classify(e)
        if kind == "network" and isinstance(e, (RuntimeError, PermissionError, AttributeError, NotImplementedError)):
            res.update(ok=None, error_kind="skipped",
                       error=f"raw TLS sockets restricted on this runtime ({type(e).__name__}); "
                             "validity inferred from the HTTPS request instead")
        else:
            res.update(ok=False, error_kind=kind, error=detail[:200])
    return res


# ----------------------------------------------------------------------------- diagnosis
def _site_key(url):
    p = urllib.parse.urlsplit(url)
    return p.netloc.lower() or url


def diagnose(url, facts, keyword=None):
    """facts: list of (tool, result) for this site. Returns a plain-language verdict + fixes + draft alert."""
    host = urllib.parse.urlsplit(url).hostname or url
    by = {}
    for tool, r in facts:
        by.setdefault(tool, r)
    dns, http, tls, remote = by.get("dns_lookup"), by.get("http_check"), by.get("tls_check"), by.get("remote_check")
    causes, fixes, notes = [], [], []
    sev, headline = "ok", f"{host} looks healthy"

    def bad(s, h, c, f):
        nonlocal sev, headline
        if sev != "critical":
            sev, headline = s, h
        causes.append(c)
        fixes.extend(x for x in f if x not in fixes)

    hk = (http or {}).get("error_kind")
    st = (http or {}).get("status")
    if dns and dns.get("ok") is False:
        if dns.get("error_kind") == "dns_temp":
            bad("critical", f"{host}: DNS lookup is failing",
                "The DNS lookup for the domain failed temporarily (resolver could not get an answer).",
                ["Check your DNS provider's status page", "Confirm the domain's nameservers (NS records) are reachable",
                 "Retry in a few minutes; if it persists, contact your DNS host"])
        else:
            bad("critical", f"{host} does not resolve (DNS failure)",
                "The domain name does not resolve to any IP address, so browsers can't find your server.",
                ["Check the domain hasn't expired at your registrar (WHOIS)",
                 "Check the A/AAAA (or CNAME) record exists at your DNS provider",
                 "If you just changed nameservers or records, wait for propagation (up to 24-48 h)"])
    elif hk in ("cert_expired", "cert_hostname", "cert_self_signed", "cert_untrusted", "tls_error") or \
            (tls and tls.get("ok") is False and str(tls.get("error_kind", "")).startswith("cert")):
        kind = hk if hk and hk.startswith(("cert", "tls")) else tls.get("error_kind")
        if kind == "cert_expired":
            bad("critical", f"{host}: TLS certificate has EXPIRED",
                "The HTTPS certificate is expired, so browsers show a full-page security warning and most visitors leave.",
                ["Renew the certificate now (Let's Encrypt: `sudo certbot renew` then reload nginx/Apache)",
                 "Check why auto-renewal didn't run (`systemctl list-timers | grep certbot` or your host's SSL panel)",
                 "If you use a CDN (Cloudflare etc.), check its edge certificate status"])
        elif kind == "cert_hostname":
            bad("critical", f"{host}: certificate doesn't match the domain",
                "The certificate served is for a different name, so browsers reject it.",
                ["Issue a certificate that covers this exact hostname (and www. if used)",
                 "Check the web server's server_name / virtual host points at the right certificate"])
        elif kind == "cert_self_signed":
            bad("critical", f"{host}: self-signed certificate",
                "The site serves a self-signed certificate that browsers don't trust.",
                ["Replace it with a free Let's Encrypt certificate (certbot) or your host's managed SSL"])
        else:
            bad("critical", f"{host}: HTTPS/TLS handshake fails",
                f"The TLS handshake failed ({(http or tls or {}).get('error')}).",
                ["Check the certificate chain is complete (include the intermediate certificate)",
                 "Check the server supports TLS 1.2+"])
    elif hk == "refused":
        bad("critical", f"{host} is DOWN: connection refused",
            "The server is reachable but nothing is accepting connections on the web port (web server or app stopped, or port closed).",
            ["Restart the web server/app (e.g. `sudo systemctl restart nginx` / your app service)",
             "Check the firewall / security group allows ports 80 and 443",
             "Check your hosting provider's status page"])
    elif hk == "timeout":
        bad("critical", f"{host} is DOWN: requests time out",
            "The server didn't answer within the time limit: overloaded, network-blocked, or the host is offline.",
            ["Check server CPU/memory and whether the process is stuck",
             "Check the firewall isn't silently dropping traffic",
             "Check your hosting provider's status page / reboot the instance"])
    elif hk in ("redirect_loop", "too_many_redirects"):
        bad("critical", f"{host}: redirect loop",
            "The site keeps redirecting and never serves a page (browsers show ERR_TOO_MANY_REDIRECTS).",
            ["Check HTTP→HTTPS and www/non-www rules aren't fighting each other",
             "If behind Cloudflare, set SSL mode to Full (not Flexible)"])
    elif hk in ("reset", "network", "dns"):
        bad("critical", f"{host} is unreachable",
            f"The request failed at the network level ({(http or {}).get('error')}).",
            ["Check the server is online and the domain points at the right IP", "Check your hosting provider's status page"])
    elif st and st >= 500:
        if st in (502, 504):
            bad("critical", f"{host} is DOWN: HTTP {st} {'Bad Gateway' if st == 502 else 'Gateway Timeout'}",
                "The proxy / load balancer is up, but the application behind it isn't responding.",
                ["Restart the app process behind the proxy (gunicorn/node/php-fpm…)",
                 "Check the app logs for a crash at startup", "Check the upstream port in the proxy config"])
        elif st == 503:
            bad("critical", f"{host} is DOWN: HTTP 503 Service Unavailable",
                "The server says it is temporarily unavailable: maintenance mode, overload, or no healthy backends.",
                ["Turn off maintenance mode if a deploy got stuck", "Check resource limits / autoscaling",
                 "Check the load balancer has healthy targets"])
        else:
            bad("critical", f"{host} is DOWN: HTTP {st} server error",
                "The application is crashing while handling the request.",
                ["Check the application error log for the stack trace", "Roll back the most recent deploy",
                 "Check the database / external services the app depends on"])
    elif st and st >= 400:
        if st == 404:
            bad("warning", f"{host}: page not found (HTTP 404)",
                "The server works but this URL doesn't exist: wrong path, or a deploy removed the page.",
                ["Check the URL / route", "Check the last deploy included this page"])
        elif st in (401, 403):
            bad("warning", f"{host}: access denied (HTTP {st})",
                "The server refuses the request: auth required, or a firewall/WAF/bot protection blocks it.",
                ["Check WAF / bot-protection rules", "Check file permissions or auth settings"])
        elif st == 429:
            bad("warning", f"{host}: rate limited (HTTP 429)", "The server is rate-limiting requests.",
                ["Check rate-limit settings / whether you're under a traffic spike"])
        else:
            bad("warning", f"{host}: client error HTTP {st}", f"The server answered HTTP {st}.", ["Check the request URL"])
    if sev == "ok" and http and st and st < 400:
        if http.get("keyword") and http.get("keyword_found") is False:
            bad("warning", f"{host}: page loads but expected text is missing",
                f"HTTP {st} but the page doesn't contain \"{http['keyword']}\": possibly a broken deploy, an error page served "
                "with 200, or a defaced/parked page.",
                ["Open the page and compare with the expected content", "Check the latest deploy / CMS changes"])
        if http.get("ms") and http["ms"] > float(cfg("SLOW_MS", "3000")):
            bad("warning", f"{host} is slow ({http['ms']} ms)", f"The page took {http['ms']} ms to respond.",
                ["Check server load and slow database queries", "Add caching / a CDN"])
    if sev != "critical" and tls and tls.get("ok") and tls.get("days_left") is not None and tls["days_left"] < 14:
        bad("warning", f"{host}: TLS certificate expires in {tls['days_left']} days",
            f"The certificate expires on {tls['not_after']} ({tls['days_left']} days).",
            ["Renew now (`sudo certbot renew`) and confirm auto-renewal is scheduled"])
    if remote and isinstance(remote, dict):
        r_ok = remote.get("status") and remote["status"] < 400
        l_ok = st and st < 400
        if r_ok and not l_ok:
            notes.append(f"From the hub worker ({remote.get('ran_on')}) the site answered HTTP {remote.get('status')}: "
                         "it may be a regional/network issue rather than a full outage.")
        elif l_ok and remote.get("error_kind"):
            notes.append(f"The hub worker could NOT reach it ({remote.get('error_kind')}): visitors in some networks may be affected.")
        elif r_ok and l_ok:
            notes.append(f"Confirmed from a second location (hub worker: HTTP {remote.get('status')}, {remote.get('ms')} ms).")
        elif remote.get("error_kind") or (remote.get("status") or 0) >= 400:
            notes.append("The hub worker sees the same failure, so it's not just my network.")
    if sev == "ok":
        bits = [f"HTTP {st}" if st else None, f"{http.get('ms')} ms" if http and http.get("ms") is not None else None]
        if tls and tls.get("ok"):
            bits.append(f"certificate valid for {tls['days_left']} more days")
        if http and http.get("keyword_found"):
            bits.append(f"found \"{http['keyword']}\"")
        causes.append("All checks passed: " + ", ".join(b for b in bits if b) + ".")
    draft = draft_alert(url, sev, headline, causes)
    return {"url": url, "host": host, "severity": sev, "headline": headline, "causes": causes, "fixes": fixes[:5],
            "notes": notes, "draft": draft, "subject": f"[{ {'critical': 'DOWN', 'warning': 'WARNING', 'ok': 'OK'}[sev] }] {host}"}


def draft_alert(url, sev, headline, causes):
    ts = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    host = urllib.parse.urlsplit(url).hostname or url
    if sev == "ok":
        return f"✅ {host} - all systems operational ({ts}). No action needed."
    tag = "Investigating - service disruption" if sev == "critical" else "Monitoring - degraded"
    impact = ("Visitors may be unable to reach the site." if sev == "critical"
              else "The site is up but something needs attention soon.")
    return (f"[{tag}] {host}\n{ts}\n{headline}.\n{impact}\nWhat we know: {causes[0] if causes else ''}\n"
            "We're working on it and will post an update within 30 minutes.")


# ----------------------------------------------------------------------------- planning
def gate_for(step):
    """Server-side gate: decided from the tool and the words, never trusted from the LLM."""
    tool = step.get("tool")
    if tool in GATED_TOOLS:
        return GATED_TOOLS[tool]
    text = (step.get("title", "") + " " + json.dumps(step.get("args", {}))).lower()
    if tool == "shell" and SHELL_OUT.search(json.dumps(step.get("args", {}))):
        return "outbound"
    if PAY_WORDS.search(text) and MONEY.search(text):
        return "payment"
    return None


def _money(text):
    m = MONEY.search(text)
    if not m:
        return None, None
    amt = m.group("amt1") or m.group("amt2")
    cur = (m.group("cur1") or m.group("cur2") or "USD").upper()
    cur = {"$": "USD", "DOLLAR": "USD", "DOLLARS": "USD", "€": "EUR", "EURO": "EUR", "EUROS": "EUR"}.get(cur, cur)
    return float(amt), cur


def find_sites(text):
    """URLs and bare domains / host:port / IPs in the text, normalized to URLs (max MAX_SITES)."""
    t = EMAIL.sub(" ", ADDR.sub(" ", text))
    t = re.sub(r"\b([a-z0-9-]+)\s+dot\s+(com|net|org|io|dev|app|ai|co|xyz|site|shop)\b", r"\1.\2", t, flags=re.I)
    sites = []
    for u in URL.findall(t):
        u = u.rstrip(".,!?:")
        if u not in sites:
            sites.append(u)
    t2 = URL.sub(" ", t)
    for m in HOSTPORT.finditer(t2):
        h = m.group(1).rstrip(".,!?:")
        host = re.split(r"[:/]", h)[0]
        tld = host.rsplit(".", 1)[-1].lower()
        if host.lower() != "localhost" and not _is_ip(host) and (tld in NOT_TLD or tld.isdigit()):
            continue
        scheme = "http" if host.lower() == "localhost" or _is_ip(host) else "https"
        u = f"{scheme}://{h}"
        if u not in sites and not any(_site_key(u) == _site_key(s) for s in sites):
            sites.append(u)
    return sites[:MAX_SITES]


def parse_intent(text):
    """Deterministic parser for the phrasings site owners actually use. Returns an intent dict."""
    low = text.lower()
    it = {"sites": find_sites(text), "keyword": None, "alert_to": [], "agents": ADDR.findall(text),
          "watch_minutes": None, "remote": bool(REMOTE_WORDS.search(text)), "commands": [], "payment": None}
    m = KEYWORD.search(text) or (QUOTED.search(text) if re.search(r"\b(for|contain|text|keyword|say|show)\b", low) else None)
    if m and "@" not in m.group(1):
        it["keyword"] = m.group(1).strip()
    if ALERT_WORDS.search(text):
        it["alert_to"] = [e for e in EMAIL.findall(text)][:3]
    if WATCH_WORDS.search(text) or (EVERY.search(text) and it["sites"]):
        e = EVERY.search(text)
        mins = 10.0
        if e:
            n = float(e.group(1) or 1)
            unit = e.group(2).lower()
            mins = n / 60 if unit.startswith("s") else n * 60 if unit.startswith("h") else n
        it["watch_minutes"] = mins
    for c in re.findall(r"`([^`]+)`", text):
        it["commands"].append(c.strip())
    pm = re.search(r"\bping\s+([\w.-]+\.[a-z]{2,}|\d{1,3}(?:\.\d{1,3}){3})\b", text, re.I)
    if pm and not it["commands"]:
        it["commands"].append(f"ping -c 3 {pm.group(1)}")
    if PAY_WORDS.search(text) and MONEY.search(text):
        amt, cur = _money(text)
        payee = re.search(r"\bto\s+([\w@.\-]+)", text)
        it["payment"] = {"amount": amt, "currency": cur or "USD", "payee": payee.group(1) if payee else "unknown", "memo": text[:200]}
    return it


def build_plan(it, hub_enabled=False):
    steps = []
    for url in it["sites"]:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
        steps.append({"title": f"DNS lookup {host}", "tool": "dns_lookup", "args": {"host": host, "site": url}})
        steps.append({"title": f"HTTP check {url}", "tool": "http_check", "args": {"url": url, "keyword": it.get("keyword"), "site": url}})
        if p.scheme == "https":
            steps.append({"title": f"TLS certificate {host}", "tool": "tls_check",
                          "args": {"host": host, "port": p.port or 443, "site": url}})
        if hub_enabled or it.get("remote"):
            steps.append({"title": f"Remote check from hub worker {url}", "tool": "remote_check",
                          "args": {"url": url, "keyword": it.get("keyword"), "site": url}})
    for c in (it.get("commands", []) if hub_enabled else [])[:2]:  # shell only ever runs on a hub worker
        steps.append({"title": f"Run `{c}` on a hub worker", "tool": "shell", "args": {"cmd": c}})
    for a in it.get("agents", [])[:2]:
        steps.append({"title": f"Second opinion from {a[:14]}…", "tool": "ask_agent",
                      "args": {"address": a, "text": "Second opinion please on this website incident. Findings so far:\n{all}"}})
    for url in it["sites"]:
        steps.append({"title": f"Diagnose {_site_key(url)} + draft status message", "tool": "diagnose",
                      "args": {"site": url, "keyword": it.get("keyword")}})
    if it["sites"]:
        for to in it.get("alert_to", []):
            steps.append({"title": f"Send alert to {to}", "tool": "send_alert", "when": "problem",
                          "args": {"to": to, "subject": "{subject}", "body": "{draft}"}})
    if it.get("payment"):
        steps.append({"title": it["payment"]["memo"], "tool": "payment", "args": dict(it["payment"])})
    return steps


INTENT_PROMPT = """You extract the intent for "AgentMesh SiteRescue", a website incident responder.
Reply with JSON only:
{"sites":["https://..."],"keyword":null,"alert_to":["email"],"watch_minutes":null,"remote":false}
- sites: websites/domains the user wants checked (normalize bare domains to https://). Never invent one.
- keyword: text the page must contain, if the user said so.
- alert_to: email addresses the user wants alerted. Never invent one.
- watch_minutes: number if the user wants recurring monitoring."""


def llm_intent(text, key=None, base=None, model=None, timeout=25):
    """ASI:One is used only as a *parser*; it cannot add tools, steps or remove gates."""
    key = key or cfg("ASI1_API_KEY")
    base = (base or cfg("ASI1_BASE_URL", "https://api.asi1.ai/v1")).rstrip("/")
    model = model or cfg("ASI1_MODEL", "asi1")
    code, out = with_retries(lambda: http_json("POST", base + "/chat/completions", {
        "model": model, "temperature": 0, "max_tokens": 400,
        "messages": [{"role": "system", "content": INTENT_PROMPT}, {"role": "user", "content": text}]},
        {"Authorization": f"Bearer {key}"}, timeout=timeout), attempts=2)
    if code != 200:
        raise RuntimeError(f"ASI:One API {code}: {str(out)[:200]}")
    content = out["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        raise ValueError("planner reply had no JSON")
    d = json.loads(m.group(0))
    sites = []
    for s in (d.get("sites") or [])[:MAX_SITES]:
        if isinstance(s, str):
            found = find_sites(s if "://" in s else s.strip())
            sites += [x for x in found if x not in sites]
    alert = [e for e in (d.get("alert_to") or []) if isinstance(e, str) and EMAIL.fullmatch(e.strip()) and e in text]
    wm = d.get("watch_minutes")
    return {"sites": sites[:MAX_SITES], "keyword": d.get("keyword") if isinstance(d.get("keyword"), str) else None,
            "alert_to": alert, "agents": ADDR.findall(text), "watch_minutes": float(wm) if isinstance(wm, (int, float)) else None,
            "remote": bool(d.get("remote")), "commands": [], "payment": None}


def make_intent(text):
    """Rules first (deterministic, no key needed); ASI:One only when the rules found nothing to check."""
    it = parse_intent(text)
    planner, note = "rules", ""
    if not it["sites"] and not it["commands"] and not it["payment"] and cfg("ASI1_API_KEY"):
        try:
            li = llm_intent(text)
            if li["sites"]:
                it, planner = li, "asi1"
        except Exception as e:
            note = f"ASI:One parser failed ({str(e)[:120]}); used rule-based parser."
    return it, planner, note


def make_plan(text, hub_enabled=False):
    it, planner, note = make_intent(text)
    steps = build_plan(it, hub_enabled)
    _number(steps)
    return {"planner": planner, "note": note, "steps": steps, "intent": it}


def _number(steps):
    for i, s in enumerate(steps, 1):
        s.update({"n": i, "gate": gate_for(s), "status": "pending", "result": None, "error": None,
                  "attempts": 0, "deadline": None, "hub_task": None, "approval": None})
    return steps


# ----------------------------------------------------------------------------- result text
def result_text(res, tool=None, limit=1500):
    if res is None:
        return ""
    if isinstance(res, str):
        return res[:limit]
    if not isinstance(res, dict):
        return json.dumps(res, ensure_ascii=False)[:limit]
    if tool == "dns_lookup" or ("addresses" in res and "host" in res):
        if res.get("ok"):
            return f"{res['host']} resolves to {', '.join(res['addresses'][:3])} ({res.get('via')})"
        return f"{res['host']}: DNS {'skipped' if res.get('error_kind') == 'skipped' else 'FAILED'} - {res.get('error')}"
    if tool in ("http_check", "remote_check") or ("final_url" in res and "redirects" in res):
        where = "" if tool != "remote_check" else f"from {res.get('ran_on', 'hub worker')}: "
        if res.get("error_kind") and not res.get("status"):
            took = f" after {res['ms']} ms" if res.get("ms") is not None else ""
            return f"{where}{res.get('url')}: FAILED ({res['error_kind']}) {res.get('error') or ''}{took}"
        bits = [f"{where}HTTP {res.get('status')} in {res.get('ms')} ms"]
        if res.get("redirects"):
            bits.append(f"{len(res['redirects'])} redirect(s) → {res.get('final_url')}")
        if res.get("title"):
            bits.append(f"title \"{res['title'][:60]}\"")
        if res.get("keyword"):
            bits.append(f"keyword \"{res['keyword']}\" {'found' if res.get('keyword_found') else 'MISSING'}")
        return ", ".join(bits)
    if tool == "tls_check" or "days_left" in res:
        if res.get("ok"):
            return f"certificate valid until {res['not_after']} ({res['days_left']} days left), issuer {res.get('issuer')}, {res.get('version')}"
        return f"TLS {'check skipped' if res.get('error_kind') == 'skipped' else 'PROBLEM'}: {res.get('error_kind')} - {res.get('error')}"
    if "severity" in res:
        return f"{res['severity'].upper()}: {res['headline']}. {' '.join(res.get('causes', []))}"
    if "stdout" in res:
        return (res.get("stdout") or "").strip()[:limit]
    if "reply" in res:
        return str(res["reply"])[:limit]
    if "receipt" in res:
        return f"receipt {res['receipt']} ({'SIMULATED' if res.get('simulated') else 'real'})"
    if "delivered_via" in res:
        return f"delivered to {res.get('to')} via {res['delivered_via']}"
    return json.dumps(res, ensure_ascii=False)[:limit]


def fill(value, job, n):
    """Replace {prev} / {all} / {draft} / {subject} placeholders with earlier step outputs."""
    if isinstance(value, dict):
        return {k: fill(v, job, n) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, job, n) for v in value]
    if not isinstance(value, str):
        return value
    done = [s for s in job["steps"][:n - 1] if s["status"] == "done"]
    prev = result_text(done[-1]["result"], done[-1]["tool"]) if done else ""
    allr = "\n".join(f"[{s['n']}] {s['tool']}: {result_text(s['result'], s['tool'], 600)}" for s in done)
    diags = [s["result"] for s in done if s["tool"] == "diagnose" and isinstance(s["result"], dict)]
    problems = [d for d in diags if d["severity"] != "ok"] or diags
    draft = "\n\n".join(d["draft"] for d in problems)
    subject = " / ".join(d["subject"] for d in problems) or "Website status"
    return value.replace("{prev}", prev).replace("{all}", allr).replace("{draft}", draft).replace("{subject}", subject)


# ----------------------------------------------------------------------------- engine
class Engine:
    STEP_TIMEOUT = 120.0
    AGENT_TIMEOUT = 45.0
    MAX_ATTEMPTS = 2

    def __init__(self, storage, hub=None, self_address=""):
        self.st = storage
        self.hub = hub or Hub()
        self.me = self_address
        self.STEP_TIMEOUT = float(cfg("STEP_TIMEOUT", self.STEP_TIMEOUT))
        self.AGENT_TIMEOUT = float(cfg("AGENT_TIMEOUT", self.AGENT_TIMEOUT))

    # -- storage helpers (JSON only)
    def _get(self, k, default=None):
        v = self.st.get(k)
        return default if v is None else v

    def _job(self, jid):
        return self._get("job:" + jid)

    def _save(self, job):
        self.st.set("job:" + job["id"], job)

    def _active(self):
        return self._get("active_jobs", [])

    def _set_active(self, ids):
        self.st.set("active_jobs", ids)

    def is_pending_agent(self, addr):
        return addr in self._get("pending_agents", {})

    # -- entry points
    def on_user_message(self, user, text, msg_id=""):
        text = (text or "").strip()
        if self.me:  # ASI:One prefixes "@<this agent's address>"; never treat ourselves as a second-opinion agent
            text = re.sub(r"@?\s*" + re.escape(self.me) + r"[:,]?", " ", text).strip()
        # ASI:One may also prefix "@<agent handle>" (e.g. "@blank-agent-949"); drop leading @mentions (not emails)
        text = re.sub(r"^(?:\s*@[\w.\-]+(?![\w.\-]*@)[:,]?\s*)+", "", text).strip()
        jid = self._get("user:" + user)
        job = self._job(jid) if jid else None
        sel = parse_selection(text)
        if job and job["state"] == "awaiting_confirmation":
            if sel is True:
                return self._decide(job, True, msg_id)
            if sel is False:
                return self._decide(job, False, msg_id)
            step = job["steps"][job["cursor"]]
            return [self._msg(user, f"Step {step['n']} is waiting for your decision. Reply **confirm** to send it or **cancel** to skip it.",
                              card=review_card(job, step))]
        low = text.lower().strip(" .!?")
        if low in ("help", "/help", "hi", "hello", "start", ""):
            return [self._msg(user, HELP)]
        if low in ("status", "/status"):
            return [self._msg(user, (render_status(job) if job else "No check yet.") + "\n\n" + self._watch_list_text(user))]
        if job and job["state"] == "running" and low in ("cancel", "stop", "abort"):
            return self._finish(job, cancelled=True)
        if job and job["state"] == "running":
            return [self._msg(user, "I'm still working on your previous check; say **status** to see it or **cancel** to stop it.")]
        wcmd = self._watch_command(user, text)
        if wcmd is not None:
            return wcmd
        resend = self._resend_draft(user, text)
        if resend is not None:
            return resend
        return self._new_job(user, text)

    def on_agent_reply(self, sender, text):
        pend = self._get("pending_agents", {})
        q = pend.get(sender) or []
        if not q:
            return []
        jid, n = q.pop(0)
        if q:
            pend[sender] = q
        else:
            pend.pop(sender, None)
        self.st.set("pending_agents", pend)
        job = self._job(jid)
        if not job:
            return []
        step = job["steps"][n - 1]
        if step["status"] != "waiting":
            return []
        step.update(status="done", result={"reply": text, "from": sender, "ran_on": "uagent"})
        self._log(job, f"step {n} answered by {sender[:16]}…")
        return self._advance(job)

    def tick(self):
        """Called on an interval: poll hub tasks, enforce timeouts, retry, run due watches."""
        out = []
        for jid in list(self._active()):
            job = self._job(jid)
            if not job or job["state"] != "running":
                continue
            step = job["steps"][job["cursor"]] if job["cursor"] < len(job["steps"]) else None
            if not step or step["status"] != "waiting":
                continue
            if step.get("hub_task"):
                try:
                    t = self.hub.status(step["hub_task"])
                except Exception as e:
                    t = None
                    self._log(job, f"hub poll error (will retry): {str(e)[:100]}")
                if t and t["status"] == "done":
                    res = t.get("result")
                    if isinstance(res, dict) and step["tool"] == "remote_check":
                        res["ran_on"] = f"hub worker {t.get('assigned_to')}"
                    step.update(status="done", result=res)
                    self._log(job, f"step {step['n']} done on hub worker {t.get('assigned_to')}")
                    out += self._advance(job)
                    continue
                if t and t["status"] in ("failed", "cancelled"):
                    out += self._retry_or_fail(job, step, t.get("error") or t["status"])
                    continue
                if t and t["status"] == "awaiting_approval" and not step.get("told_owner"):
                    step["told_owner"] = True
                    self._save(job)
                    out.append(self._msg(job["user"], f"Step {step['n']} is confirmed by you and now waits for the hub owner's "
                                                       "approval (no approver identity configured on this agent)."))
            if step["deadline"] and now() > step["deadline"]:
                if step.get("hub_task"):
                    self.hub.cancel(step["hub_task"])
                if step["tool"] == "ask_agent":
                    self._drop_pending(step["args"].get("address"), job["id"], step["n"])
                out += self._retry_or_fail(job, step, f"timed out after {int(step['_timeout'])}s")
        try:
            out += self.watch_tick()
        except Exception:  # a broken watch must never break job polling
            pass
        return out

    # -- watches ------------------------------------------------------------------------------
    def _watches(self, user):
        return self._get("watches:" + user, [])

    def _set_watches(self, user, ws):
        self.st.set("watches:" + user, ws)
        users = self._get("watch_users", [])
        if ws and user not in users:
            users.append(user)
        if not ws and user in users:
            users.remove(user)
        self.st.set("watch_users", users)

    def _watch_list_text(self, user):
        ws = self._watches(user)
        if not ws:
            return "No active watches."
        lines = [f"**Active watches** ({len(ws)}/{MAX_WATCHES_PER_USER}):"]
        for w in ws:
            lines.append(f"• `{w['id']}` {w['url']} every {w['minutes']:g} min, last state: {w.get('last_state') or 'pending'}"
                         + (f", email alert → {', '.join(w['alert_to'])} (asks you first)" if w.get("alert_to") else ""))
        return "\n".join(lines)

    def _watch_command(self, user, text):
        low = text.lower()
        if re.fullmatch(r"\s*(please\s+)?((list|show|see|view|check)\s+)?((my|all|active|current)\s+)*(watches|watchlist|watch list|monitors|watched sites)(\s+(list|status))?\s*[?.!]?", low) \
                or (re.search(r"\b(watches|watchlist|watch list|monitors)\b", low) and not find_sites(text)
                    and not re.search(r"\b(stop|unwatch|cancel|remove|delete)\b", low)):
            return [self._msg(user, self._watch_list_text(user), end=True)]
        if re.search(r"\b(stop|unwatch|cancel|remove|delete)\b.*\b(watch\w*|monitor\w*)\b|\bunwatch\b", low):
            ws = self._watches(user)
            if re.search(r"\ball\b", low):
                keep = []
            else:
                sites = [_site_key(s) for s in find_sites(text)]
                ids = re.findall(r"\b([0-9a-f]{6})\b", low)
                keep = [w for w in ws if not (_site_key(w["url"]) in sites or w["id"] in ids)]
                if len(keep) == len(ws) and len(ws) == 1 and not sites and not ids:
                    keep = []
            removed = [w["url"] for w in ws if w not in keep]
            self._set_watches(user, keep)
            msg = (f"Stopped watching {', '.join(removed)}." if removed else "No matching watch found.") + "\n" + self._watch_list_text(user)
            return [self._msg(user, msg, end=True)]
        it = parse_intent(text)
        if it["watch_minutes"] is not None and it["sites"]:
            return self._add_watch(user, it)
        return None

    def _add_watch(self, user, it):
        ws = self._watches(user)
        url = it["sites"][0]
        mins = max(float(it["watch_minutes"]), 5.0)
        mins = min(mins, 1440.0)
        clamped = mins != float(it["watch_minutes"])
        existing = [w for w in ws if w["url"].rstrip("/") == url.rstrip("/")]
        if not existing and len(ws) >= MAX_WATCHES_PER_USER:
            return [self._msg(user, f"You already have {MAX_WATCHES_PER_USER} watches (the maximum). Say **stop watching <url>** first.\n"
                                    + self._watch_list_text(user), end=True)]
        if not existing and sum(len(self._watches(u)) for u in self._get("watch_users", [])) >= MAX_WATCHES_TOTAL:
            return [self._msg(user, "This agent is at its total watch capacity right now; try again later.", end=True)]
        diag = self._probe(url, it.get("keyword"))
        w = existing[0] if existing else {"id": uuid.uuid4().hex[:6], "url": url, "created": now()}
        w.update(minutes=mins, keyword=it.get("keyword"), alert_to=it.get("alert_to", []),
                 last_state=diag["severity"], last_headline=diag["headline"], last_check=now(),
                 next_due=now() + mins * 60 * watch_scale(), fails=0)
        ws = [x for x in ws if x["id"] != w["id"]] + [w]
        self._set_watches(user, ws)
        self._remember_draft(user, diag)
        icon = SEV_ICON[diag["severity"]]
        lines = [f"👀 Watching **{url}** every {mins:g} min" + (" (minimum is 5 min)" if clamped and float(it['watch_minutes']) < 5 else "")
                 + f". Watch id `{w['id']}`.",
                 f"First check: {icon} {diag['headline']}."]
        if w["alert_to"]:
            lines.append(f"If it goes down or recovers I'll message you here and draft an email to {', '.join(w['alert_to'])}; "
                         "nothing is emailed until you **confirm**.")
        else:
            lines.append("If it goes down or recovers I'll message you here.")
        lines.append("Say **watches** to list them or **stop watching " + url + "** to stop.")
        return [self._msg(user, "\n".join(lines), end=True)]

    def _probe(self, url, keyword=None):
        p = urllib.parse.urlsplit(url)
        facts = [("dns_lookup", dns_lookup(p.hostname or "")), ("http_check", http_check(url, keyword))]
        if p.scheme == "https":
            facts.append(("tls_check", tls_check(p.hostname or "", p.port or 443)))
        return diagnose(url, facts, keyword)

    def watch_tick(self):
        out, ran = [], 0
        for user in list(self._get("watch_users", [])):
            ws = self._watches(user)
            changed = False
            for w in ws:
                if ran >= WATCHES_PER_TICK or now() < w.get("next_due", 0):
                    continue
                ran += 1
                diag = self._probe(w["url"], w.get("keyword"))
                prev = w.get("last_state")
                w.update(last_check=now(), next_due=now() + w["minutes"] * 60 * watch_scale(),
                         last_state=diag["severity"], last_headline=diag["headline"])
                changed = True
                if diag["severity"] != prev:
                    out += self._watch_alert(user, w, diag, prev)
            if changed:
                self._set_watches(user, ws)
        return out

    def _watch_alert(self, user, w, diag, prev):
        self._remember_draft(user, diag)
        recovered = diag["severity"] == "ok"
        icon = SEV_ICON[diag["severity"]]
        head = (f"✅ **Recovered:** {w['url']} is back to normal (was {prev})." if recovered
                else f"{icon} **Watch alert:** {diag['headline']}")
        body = [head]
        if not recovered:
            body += ["", "**Likely cause:** " + " ".join(diag["causes"]), "**Try this:**"] + [f"{i}. {f}" for i, f in enumerate(diag["fixes"], 1)]
        draft = diag["draft"] if not recovered else (f"[Resolved] {diag['host']} is back up ({time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}). "
                                                     "Thanks for your patience.")
        jid = self._get("user:" + user)
        cur = self._job(jid) if jid else None
        busy = cur and cur["state"] in ("running", "awaiting_confirmation")
        if not w.get("alert_to") or busy:  # otherwise the confirmation prompt right after shows the exact draft
            body += ["", "**Draft status message:**", "> " + draft.replace("\n", "\n> ")]
        if not w.get("alert_to") or busy:
            if w.get("alert_to"):
                body.append(f"\n(Finish your current step first, then say **send the alert to {w['alert_to'][0]}** to email it.)")
            return [self._msg(user, "\n".join(body), end=True)]
        steps = _number([{"title": f"Send {'recovery' if recovered else 'alert'} to {to}", "tool": "send_alert",
                          "args": {"to": to, "subject": ("[RESOLVED] " if recovered else "") + diag["subject"], "body": draft}}
                         for to in w["alert_to"]])
        job = self._create_job(user, f"watch {w['id']} {w['url']}: {prev} → {diag['severity']}", steps, "watch")
        return [self._msg(user, "\n".join(body))] + self._advance(job)

    def _remember_draft(self, user, diag):
        if diag["severity"] != "ok":
            self.st.set("draft:" + user, {"url": diag["url"], "subject": diag["subject"], "body": diag["draft"], "ts": now()})

    def _resend_draft(self, user, text):
        if find_sites(text) or not re.search(r"\b(send|email|mail|forward|notify|alert)\b", text, re.I):
            return None
        tos = EMAIL.findall(text)
        if not tos:
            return None
        d = self._get("draft:" + user)
        if not d:
            return [self._msg(user, "I don't have a drafted alert yet. Ask me to check a site first, e.g. **check example.com**.", end=True)]
        steps = _number([{"title": f"Send alert to {to}", "tool": "send_alert",
                          "args": {"to": to, "subject": d["subject"], "body": d["body"]}} for to in tos[:3]])
        job = self._create_job(user, text, steps, "rules")
        return [self._msg(user, f"Using the last drafted alert for {d['url']}.")] + self._advance(job)

    # -- internals
    def _msg(self, to, text, card=None, end=False):
        return {"to": to, "kind": "user", "text": text, "card": card, "end": end}

    def _log(self, job, line):
        job.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {line}")
        job["log"] = job["log"][-40:]
        self._save(job)

    def _create_job(self, user, text, steps, planner):
        job = {"id": uuid.uuid4().hex[:10], "user": user, "request": text, "state": "running", "cursor": 0,
               "planner": planner, "steps": steps, "created": now(), "log": []}
        self.st.set("user:" + user, job["id"])
        self._set_active(self._active() + [job["id"]])
        self._log(job, f"planned {len(steps)} steps with {planner}")
        return job

    def _new_job(self, user, text):
        plan = make_plan(text, self.hub.enabled)
        if not plan["steps"]:
            return [self._msg(user, "I couldn't find a website in that. Try **check example.com** or "
                                    "**my site https://example.com is down**.\n\n" + HELP, end=True)]
        job = self._create_job(user, text, plan["steps"], plan["planner"])
        return [self._msg(user, render_plan(job, plan["note"]))] + self._advance(job)

    def _problem_found(self, job, n):
        return any(s["tool"] == "diagnose" and s["status"] == "done" and isinstance(s["result"], dict)
                   and s["result"].get("severity") != "ok" for s in job["steps"][:n - 1])

    def _advance(self, job):
        """Run steps from the cursor until one must wait (hub/agent/approval) or the job ends."""
        out = []
        while job["cursor"] < len(job["steps"]):
            step = job["steps"][job["cursor"]]
            if step["status"] in ("done", "failed", "skipped"):
                job["cursor"] += 1
                continue
            if step.get("when") == "problem" and not self._problem_found(job, step["n"]):
                step.update(status="skipped", error="site is healthy - no alert needed")
                job["cursor"] += 1
                continue
            if step["gate"] and not step.get("approval"):
                step["status"] = "awaiting_approval"
                step["args"] = fill(step["args"], job, step["n"])  # show the user exactly what will go out
                job["state"] = "awaiting_confirmation"
                self._log(job, f"step {step['n']} gated ({step['gate']}) - asking user")
                out.append(self._msg(job["user"], approval_text(step), card=review_card(job, step)))
                self._save(job)
                return out
            out += self._start(job, step)
            if step["status"] == "waiting":
                self._save(job)
                return out
            job["cursor"] += 1
        return out + self._finish(job)

    def _facts_for(self, job, n, site):
        return [(s["tool"], s["result"]) for s in job["steps"][:n - 1]
                if s["status"] == "done" and s["args"].get("site") == site and isinstance(s["result"], dict)]

    def _start(self, job, step):
        step["attempts"] += 1
        args = fill(step["args"], job, step["n"])
        tool = step["tool"]
        out = []
        try:
            if tool == "dns_lookup":
                step.update(status="done", result=dns_lookup(args.get("host", "")))
            elif tool == "http_check":
                step.update(status="done", result=http_check(args.get("url", ""), args.get("keyword")))
            elif tool == "tls_check":
                step.update(status="done", result=tls_check(args.get("host", ""), int(args.get("port") or 443)))
            elif tool == "diagnose":
                d = diagnose(args["site"], self._facts_for(job, step["n"], args["site"]), args.get("keyword"))
                agent_notes = [s["result"].get("reply") for s in job["steps"][:step["n"] - 1]
                               if s["tool"] == "ask_agent" and s["status"] == "done" and isinstance(s["result"], dict)]
                if agent_notes:
                    d["notes"].append("Second opinion: " + str(agent_notes[0])[:300])
                self._remember_draft(job["user"], d)
                step.update(status="done", result=d)
            elif tool == "ask_agent":
                addr = args.get("address", "")
                if not ADDR.fullmatch(addr or ""):
                    raise ValueError(f"not an agent address: {addr!r}")
                pend = self._get("pending_agents", {})
                pend.setdefault(addr, []).append([job["id"], step["n"]])
                self.st.set("pending_agents", pend)
                step.update(status="waiting", deadline=now() + self.AGENT_TIMEOUT, _timeout=self.AGENT_TIMEOUT)
                out.append({"to": addr, "kind": "agent", "text": str(args.get("text", ""))})
                self._log(job, f"step {step['n']} sent to agent {addr[:16]}… (attempt {step['attempts']})")
            elif tool == "remote_check" and not self.hub.enabled:
                step.update(status="skipped", error="no AgentMesh hub worker configured (set MESH_HUB/MESH_TOKEN) - remote check skipped")
            elif tool in ("remote_check", "shell", "send_alert", "payment"):
                if not self.hub.enabled:
                    if tool == "shell":
                        raise RuntimeError("shell steps need an AgentMesh hub worker (MESH_HUB/MESH_TOKEN not set)")
                    step.update(status="done", result=self._local_fallback(tool, args, job))
                else:
                    kind, caps = {"remote_check": ("site_check", ["http"]), "shell": ("shell", ["shell"]),
                                  "send_alert": ("send_message", ["outbox"]), "payment": ("payment", ["payments"])}[tool]
                    payload = {k: v for k, v in args.items() if k != "site"}
                    t = self.hub.dispatch(f"[{job['id']}#{step['n']}] {step['title'][:60]}", kind, payload, caps,
                                          idem=f"{job['id']}-{step['n']}-{step['attempts']}")
                    step.update(status="waiting", hub_task=t["id"], deadline=now() + self.STEP_TIMEOUT, _timeout=self.STEP_TIMEOUT)
                    self._log(job, f"step {step['n']} dispatched to hub as {t['id']} ({t['status']})")
                    if t["status"] == "awaiting_approval":
                        ok = self.hub.approve(t["id"], step.get("approval") or {})
                        self._log(job, f"hub approval for {t['id']}: {'granted by approver identity' if ok else 'pending hub owner'}")
            else:
                raise ValueError(f"unknown tool {tool}")
        except Exception as e:
            return out + self._retry_or_fail(job, step, f"{type(e).__name__}: {str(e)[:200]}", inline=True)
        return out

    def _local_fallback(self, tool, args, job):
        if tool == "send_alert":  # no hub: record to a local outbox file (stub, clearly labelled)
            rec = {"ts": now(), "to": args.get("to"), "subject": args.get("subject"), "body": args.get("body")}
            path = cfg("DISPATCHER_OUTBOX", "dispatcher_outbox.jsonl")
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                via = f"local-outbox-stub:{path}"
            except OSError:  # e.g. read-only filesystem on a hosted runtime
                via = "outbox-stub (not persisted: no hub configured, filesystem read-only)"
            return {"delivered_via": via, **rec}
        if tool == "payment":
            return {"simulated": True, "receipt": "SIM-" + uuid.uuid4().hex[:10].upper(), "amount": args.get("amount"),
                    "currency": args.get("currency"), "payee": args.get("payee"), "note": "Payment stub: no funds moved."}
        raise ValueError(tool)

    def _retry_or_fail(self, job, step, err, inline=False):
        self._log(job, f"step {step['n']} attempt {step['attempts']} failed: {err}")
        out = []
        if step["attempts"] < self.MAX_ATTEMPTS and step["tool"] not in ("diagnose",):
            step.update(status="pending", hub_task=None, deadline=None, error=err)
            out.append(self._msg(job["user"], f"Step {step['n']} ({step['tool']}) failed: {err}. Retrying "
                                              f"(attempt {step['attempts'] + 1}/{self.MAX_ATTEMPTS})…"))
            if inline:  # we're already inside _advance; let it pick the step up again
                started = self._start(job, step)
                return out + started
            return out + self._advance(job)
        step.update(status="failed", error=err, deadline=None)
        if inline:
            return out
        job["cursor"] += 1
        return out + self._advance(job)

    def _drop_pending(self, addr, jid, n):
        pend = self._get("pending_agents", {})
        if addr in pend:
            pend[addr] = [x for x in pend[addr] if x != [jid, n]]
            if not pend[addr]:
                pend.pop(addr)
            self.st.set("pending_agents", pend)

    def _decide(self, job, yes, msg_id):
        step = job["steps"][job["cursor"]]
        job["state"] = "running"
        if yes:
            step["approval"] = {"chat_user": job["user"], "chat_msg_id": str(msg_id), "ts": now(), "gate": step["gate"]}
            step["status"] = "pending"
            self._log(job, f"user CONFIRMED step {step['n']} (msg {msg_id})")
            out = [self._msg(job["user"], f"Confirmed. Running step {step['n']} ({step['tool']})…")]
        else:
            step.update(status="skipped", error="cancelled by user")
            self._log(job, f"user CANCELLED step {step['n']}")
            out = [self._msg(job["user"], f"OK, step {step['n']} ({step['tool']}) will NOT run. Nothing was sent.")]
            job["cursor"] += 1
        self._save(job)
        return out + self._advance(job)

    def _finish(self, job, cancelled=False):
        if cancelled:
            for s in job["steps"]:
                if s["status"] in ("pending", "waiting", "awaiting_approval"):
                    if s.get("hub_task"):
                        self.hub.cancel(s["hub_task"])
                    s.update(status="skipped", error="job cancelled")
        job["state"] = "cancelled" if cancelled else "finished"
        job["finished"] = now()
        self._save(job)
        self._set_active([j for j in self._active() if j != job["id"]])
        return [self._msg(job["user"], render_result(job), end=True)]


# ----------------------------------------------------------------------------- rendering & parsing
HELP = (f"**{AGENT_NAME}** - your website incident responder. Tell me a site is down (or just give me a URL) and I'll "
        "check DNS, HTTP status and response time, redirects, the TLS certificate and (optionally) a keyword on the page, "
        "explain the likely cause in plain language with fixes, and draft a status-page / alert message. "
        "I never send an alert until you say **confirm**.\n\n"
        "Try:\n• *my site example.com is down*\n• *check https://example.com for \"Example Domain\"*\n"
        "• *check https://myshop.com and alert ops@myshop.com if it's down*\n"
        "• *watch https://myshop.com every 10 minutes and alert me*\n\n"
        "Commands: **status**, **watches**, **stop watching <url>**, **cancel**.")
ICON = {"done": "✅", "failed": "❌", "skipped": "⏭️", "pending": "•", "waiting": "⏳", "awaiting_approval": "🔒"}
SEV_ICON = {"ok": "🟢", "warning": "🟠", "critical": "🔴"}
WHERE = {"dns_lookup": "agent", "http_check": "agent", "tls_check": "agent", "remote_check": "hub worker",
         "shell": "hub worker", "ask_agent": "other agent", "diagnose": "agent", "send_alert": "outbox (hub/SMTP)",
         "payment": "payment worker (stub)"}


def render_plan(job, note=""):
    lines = [f"🛟 **Checking now** (job `{job['id']}`, planner: {job['planner']})"]
    for s in job["steps"]:
        g = "  🔒 asks you first" if s["gate"] else ""
        cond = " (only if a problem is found)" if s.get("when") == "problem" else ""
        lines.append(f"{s['n']}. {s['title'][:110]}{cond}{g}")
    if note:
        lines.append(f"_Note: {note}_")
    return "\n".join(lines)


def render_status(job):
    lines = [f"Job `{job['id']}` - {job['state']}"]
    for s in job["steps"]:
        lines.append(f"{ICON.get(s['status'], '?')} {s['n']}. {s['tool']}: {s['status']}"
                     + (f" ({s['error']})" if s.get("error") and s["status"] != "done" else ""))
    return "\n".join(lines)


def render_result(job):
    diags = [s for s in job["steps"] if s["tool"] == "diagnose" and s["status"] == "done"]
    lines = []
    for d in diags:
        r = d["result"]
        lines.append(f"{SEV_ICON[r['severity']]} **{r['headline']}**")
        lines.append("**What's going on:** " + " ".join(r["causes"]))
        for n_ in r.get("notes", []):
            lines.append("_" + n_ + "_")
        if r["fixes"]:
            lines.append("**Try this:**")
            lines += [f"{i}. {f}" for i, f in enumerate(r["fixes"], 1)]
        if r["severity"] != "ok":
            lines.append("**Draft status message:**")
            lines.append("> " + r["draft"].replace("\n", "\n> "))
        lines.append("")
    sends = [s for s in job["steps"] if s["tool"] == "send_alert"]
    if not diags and sends:
        okd = [s["args"].get("to") for s in sends if s["status"] == "done"]
        lines.append(f"📨 Alert sent to {', '.join(okd)}." if okd else "Nothing was sent.")
    lines.append(f"**Checks** (job `{job['id']}`" + (", cancelled" if job["state"] == "cancelled" else "") + "):")
    for s in job["steps"]:
        if s["tool"] == "diagnose":
            continue
        if s["status"] == "done":
            r_ = s["result"] if isinstance(s["result"], dict) else {}
            bad = r_.get("ok") is False or bool(r_.get("error_kind")) or (isinstance(r_.get("status"), int) and r_["status"] >= 400)
            lines.append(f"{'⚠️' if bad else ICON['done']} {s['title'][:70]}: {result_text(s['result'], s['tool'], 260)}")
        else:
            lines.append(f"{ICON.get(s['status'], '?')} {s['title'][:70]}: {s.get('error') or s['status']}")
    problems = [d for d in diags if d["result"]["severity"] != "ok"]
    has_send = any(s["tool"] == "send_alert" for s in job["steps"])
    if problems and not has_send:
        lines.append("\nWant me to send the draft? Say **send the alert to you@example.com**, or **watch "
                     f"{problems[0]['result']['url']} every 10 minutes** to get told when it recovers.")
    return "\n".join(lines).strip()


def approval_text(step):
    a = step["args"]
    if step["gate"] == "payment":
        what = f"pay **{a.get('amount')} {a.get('currency')}** to **{a.get('payee')}**"
    else:
        what = (f"send this alert to **{a.get('to')}** (subject: {a.get('subject')})\n> "
                + str(a.get("body", ""))[:900].replace("\n", "\n> "))
    return (f"🔒 Step {step['n']} needs your explicit confirmation before I {what}\n\n"
            "Reply **confirm** to send it, or **cancel** to skip it.")


def review_card(job, step):
    a = step["args"]
    rows = [{"label": "Job", "value": job["id"]}, {"label": "Step", "value": f"{step['n']}. {step['tool']}"},
            {"label": "Gate", "value": step["gate"]}]
    if step["gate"] == "payment":
        rows += [{"label": "Amount", "value": f"{a.get('amount')} {a.get('currency')}"}, {"label": "Payee", "value": str(a.get("payee"))}]
    else:
        rows += [{"label": "To", "value": str(a.get("to"))}, {"label": "Subject", "value": str(a.get("subject"))[:120]},
                 {"label": "Message", "value": str(a.get("body", ""))[:300]}]
    return {"title": "Send this alert?" if step["gate"] == "outbound" else "Confirm payment?", "summary_rows": rows,
            "approve_cta": {"label": "Confirm", "primary": True, "selection": {"action": "confirm", "job": job["id"], "step": step["n"]}},
            "reject_cta": {"label": "Cancel", "selection": {"action": "cancel", "job": job["id"], "step": step["n"]}}}


def card_metadata(card):
    return {"card_protocol_version": "1", "requires_card_interaction": "true", "card_kind": "review",
            "card_payload": json.dumps(card), "preferred_drawer_width_px": "480"}


def parse_selection(text):
    """True = confirm, False = cancel, None = neither. Accepts card JSON (direct @mention) or prose (planner)."""
    t = (text or "").strip()
    try:
        d = json.loads(t)
        if isinstance(d, dict) and d.get("action") in ("confirm", "cancel"):
            return d["action"] == "confirm"
    except (ValueError, TypeError):
        pass
    if len(t) > 300:
        return None
    no, yes = bool(NO.search(t)), bool(YES.search(t))
    if no and not yes:
        return False
    if yes and not no:
        return True
    if yes and no:  # e.g. "The user clicked Confirm (not cancel)" - prefer an explicit 'confirm' token
        return True if re.search(r"\bconfirm", t, re.I) and not re.search(r"\bcancel(l?ed)? (the|this)", t, re.I) else False
    return None


class DictStorage:
    """In-memory storage for tests; ctx.storage has the same get/set surface."""

    def __init__(self):
        self.d = {}

    def get(self, k):
        v = self.d.get(k)
        return json.loads(v) if v is not None else None

    def set(self, k, v):
        self.d[k] = json.dumps(v)
