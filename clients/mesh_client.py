#!/usr/bin/env python3
"""
AgentMesh 客户端（单文件、零依赖，可直接 curl 到任何云沙盒里跑）

  curl -s $HUB/client.py -o mesh_client.py

两种用法：
  1) Agent 亲自干活（推荐给豆包/Manus/ChatGPT Agent 等"有沙盒的 LLM agent"）
       python3 mesh_client.py next            # 领一个任务，打印指令
       python3 mesh_client.py done T_ID "结果"  # 回报
       python3 mesh_client.py done T_ID --file out.png   # 附件走 artifact，不塞 JSON
  2) 无人值守执行器（本地电脑 / VPS / Colab GPU）
       python3 mesh_client.py worker --mode shell --allow git,python3,nvidia-smi

  其他：dispatch / status / upload
环境变量：MESH_HUB, MESH_TOKEN（也可 --hub --token）
"""
import argparse, json, os, shlex, subprocess, sys, threading, time, urllib.error, urllib.request

UA = "agentmesh-client/1.0"


class Mesh:
    def __init__(self, hub, token, timeout=40):
        self.hub, self.token, self.timeout = hub.rstrip("/"), token, timeout

    def req(self, method, path, body=None, raw=None, ctype="application/json", timeout=None):
        data = raw if raw is not None else (json.dumps(body, ensure_ascii=False).encode() if body is not None else None)
        r = urllib.request.Request(self.hub + path, data=data, method=method,
                                   headers={"Authorization": f"Bearer {self.token}", "Content-Type": ctype, "User-Agent": UA})
        try:
            with urllib.request.urlopen(r, timeout=timeout or self.timeout) as resp:
                b = resp.read()
                return json.loads(b) if b else {}
        except urllib.error.HTTPError as e:
            try:
                return {"http_error": e.code, **json.loads(e.read() or b"{}")}
            except Exception:
                return {"http_error": e.code}

    def lease(self, wait=20, lease_seconds=120):
        return self.req("POST", "/v1/lease", {"wait": wait, "lease_seconds": lease_seconds}, timeout=wait + 15).get("task")

    def heartbeat(self, tid, extend=120):
        return self.req("POST", f"/v1/tasks/{tid}/heartbeat", {"extend": extend})

    def complete(self, tid, result=None, status="done", error=None, artifacts=None, followups=None, retry=False):
        body = {"status": status, "result": result, "error": error, "artifacts": artifacts or [],
                "followups": followups or [], "retry": retry}
        # ACK 必达：网络抖动时重试，服务端幂等
        for i in range(6):
            try:
                return self.req("POST", f"/v1/tasks/{tid}/complete", body)
            except Exception:
                time.sleep(min(2 ** i, 20))
        raise RuntimeError("complete failed after retries")

    def dispatch(self, title, instructions=None, kind="generic", required_caps=None, target=None, **kw):
        body = {"title": title, "kind": kind, "payload": {"instructions": instructions or title, **kw.pop("payload", {})},
                "required_caps": required_caps or [], "target": target, **kw}
        return self.req("POST", "/v1/tasks", body)

    def status(self, tid=None):
        return self.req("GET", f"/v1/tasks/{tid}" if tid else "/v1/tasks")

    def upload(self, path, mime=None):
        with open(path, "rb") as f:
            data = f.read()
        name = os.path.basename(path)
        return self.req("PUT", f"/v1/artifacts?name={urllib.request.quote(name)}", raw=data,
                        ctype=mime or "application/octet-stream", timeout=300)


class Beat(threading.Thread):
    """后台心跳：长任务不会因为租约到期被别人抢走。"""
    def __init__(self, m, tid, every=40):
        super().__init__(daemon=True); self.m, self.tid, self.every, self.stop = m, tid, every, threading.Event()

    def run(self):
        while not self.stop.wait(self.every):
            try:
                self.m.heartbeat(self.tid)
            except Exception:
                pass


def run_shell(task, allow, timeout):
    p = task.get("payload") or {}
    cmd = p.get("cmd") or p.get("instructions") or ""
    argv = cmd if isinstance(cmd, list) else shlex.split(cmd)
    if not argv:
        return "error", None, "empty command"
    if allow and argv[0] not in allow:
        return "error", None, f"command '{argv[0]}' not in allowlist {sorted(allow)}"
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=p.get("cwd") or None)
        out = {"exit": cp.returncode, "stdout": cp.stdout[-20000:], "stderr": cp.stderr[-5000:]}
        return ("done" if cp.returncode == 0 else "error"), out, (None if cp.returncode == 0 else f"exit {cp.returncode}")
    except subprocess.TimeoutExpired:
        return "error", None, f"timeout {timeout}s"


def site_probe(url, keyword=None, timeout=10):
    """Remote website check for AgentMesh SiteRescue, run from this worker's network (stdlib only):
    DNS resolution, HTTP status/time/redirects/keyword, TLS days left. Never raises."""
    import re, socket, ssl, urllib.error, urllib.parse, urllib.request as ur
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    out = {"url": url, "final_url": url, "status": None, "ms": None, "redirects": [], "keyword": keyword,
           "keyword_found": None, "error_kind": None, "error": None, "dns": None, "tls_days_left": None,
           "ran_on": f"worker@{socket.gethostname()}"}
    if not url.startswith(("http://", "https://")):
        out.update(error_kind="bad_url", error=f"bad url {url!r}")
        return out
    try:
        out["dns"] = sorted({i[4][0] for i in socket.getaddrinfo(host, None)})[:4]
    except Exception as e:
        out.update(error_kind="dns", error=str(e)[:160])
        return out
    ca = os.environ.get("TLS_CA_FILE")
    ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
    t0 = time.time()
    try:
        r = ur.build_opener(ur.HTTPSHandler(context=ctx)).open(
            ur.Request(url, headers={"User-Agent": "agentmesh-worker/2.0"}), timeout=timeout)
        status, body, final = r.status, r.read(500_000), r.geturl()
    except urllib.error.HTTPError as e:
        status, body, final = e.code, b"", url
    except Exception as e:
        reason = getattr(e, "reason", e)
        txt = str(reason).lower()
        kind = ("cert_expired" if "expired" in txt else "tls_error" if isinstance(reason, ssl.SSLError)
                else "refused" if "refused" in txt else "timeout" if "timed out" in txt else "network")
        out.update(error_kind=kind, error=str(reason)[:160], ms=int((time.time() - t0) * 1000))
        return out
    out.update(status=status, final_url=final, ms=int((time.time() - t0) * 1000))
    if final != url:
        out["redirects"] = [{"from": url, "to": final}]
    if keyword:
        out["keyword_found"] = keyword.lower() in re.sub(r"<[^>]+>", " ", body.decode("utf-8", "replace")).lower()
    if p.scheme == "https":
        try:
            with socket.create_connection((host, p.port or 443), timeout=timeout) as raw:
                with ctx.wrap_socket(raw, server_hostname=host) as s:
                    exp = ssl.cert_time_to_seconds(s.getpeercert()["notAfter"])
            out["tls_days_left"] = int((exp - time.time()) // 86400)
        except Exception:
            pass
    return out


def run_tool(task, allow, timeout):
    """--mode tools: a small multi-tool executor used by AgentMesh SiteRescue (remote checks, alerts).
    kinds: http_get (real HTTP fetch), site_check (remote website check), shell (allowlisted), send_message (outbox file, or SMTP if configured),
    payment (SIMULATED receipt - no money moves), anything else -> echo."""
    import hashlib, re, urllib.request as ur
    kind = (task.get("kind") or "generic").lower()
    p = task.get("payload") or {}
    if kind == "http_get":
        url = p.get("url") or ""
        if not url.startswith(("http://", "https://")):
            return "error", None, f"bad url {url!r}"
        req = ur.Request(url, headers={"User-Agent": "agentmesh-worker/2.0"})
        try:
            with ur.urlopen(req, timeout=min(timeout, 30)) as r:
                raw = r.read(2_000_000)
                ctype = r.headers.get("Content-Type", "")
                status = r.status
        except Exception as e:  # network errors are retryable
            return "error", None, f"fetch failed: {e}"
        text = raw.decode("utf-8", "replace")
        title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text, flags=re.S | re.I)
        body = re.sub(r"<[^>]+>", " ", body); body = re.sub(r"\s+", " ", body).strip()
        return "done", {"url": url, "status": status, "content_type": ctype, "bytes": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest()[:16],
                        "title": (title.group(1).strip() if title else ""), "text": body[:4000]}, None
    if kind == "site_check":
        return "done", site_probe(p.get("url") or "", p.get("keyword"), min(timeout, 15)), None
    if kind == "shell":
        return run_shell(task, allow, timeout)
    if kind == "send_message":
        rec = {"ts": time.time(), "to": p.get("to"), "subject": p.get("subject"), "body": p.get("body"), "task": task["id"]}
        if os.environ.get("SMTP_HOST") and "@" in str(p.get("to")):
            import smtplib
            from email.mime.text import MIMEText
            msg = MIMEText(str(p.get("body") or ""), "plain", "utf-8")
            msg["Subject"], msg["From"], msg["To"] = str(p.get("subject") or "AgentMesh"), os.environ["SMTP_USER"], p["to"]
            with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 465)), timeout=30) as smtp:
                smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"]); smtp.send_message(msg)
            return "done", {"delivered_via": "smtp", **rec}, None
        path = os.environ.get("MESH_OUTBOX", "outbox.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return "done", {"delivered_via": f"outbox:{os.path.abspath(path)}", **rec}, None
    if kind == "payment":
        rid = "SIM-" + hashlib.sha256(f"{task['id']}".encode()).hexdigest()[:10].upper()
        return "done", {"simulated": True, "receipt": rid, "amount": p.get("amount"), "currency": p.get("currency"),
                        "payee": p.get("payee"), "note": "Payment stub: no funds moved."}, None
    return "done", {"echo": p}, None


def worker(m, mode, allow, timeout, once=False):
    backoff = 1
    print(f"[mesh] worker started mode={mode} hub={m.hub}", flush=True)
    while True:
        try:
            t = m.lease(wait=20)
            backoff = 1
        except Exception as e:
            print(f"[mesh] lease error {e}; retry in {backoff}s", flush=True)
            time.sleep(backoff); backoff = min(backoff * 2, 60); continue
        if not t:
            if once:
                return
            continue
        print(f"[mesh] got {t['id']} {t['title']}", flush=True)
        b = Beat(m, t["id"]); b.start()
        try:
            if mode == "echo":
                st, res, err = "done", {"echo": t["payload"]}, None
            elif mode == "tools":
                st, res, err = run_tool(t, allow, timeout)
            else:
                st, res, err = run_shell(t, allow, timeout)
        except Exception as e:
            st, res, err = "error", None, repr(e)
        finally:
            b.stop.set()
        m.complete(t["id"], res, status=st, error=err,
                   retry=(st == "error" and any(x in (err or "") for x in ("timeout", "fetch failed"))))
        print(f"[mesh] {t['id']} -> {st}", flush=True)
        if once:
            return


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", default=os.environ.get("MESH_HUB"))
    ap.add_argument("--token", default=os.environ.get("MESH_TOKEN"))
    sp = ap.add_subparsers(dest="cmd", required=True)
    n = sp.add_parser("next"); n.add_argument("--wait", type=int, default=10)
    d = sp.add_parser("done"); d.add_argument("task_id"); d.add_argument("result", nargs="?", default="")
    d.add_argument("--error", action="store_true"); d.add_argument("--file", action="append", default=[])
    hb = sp.add_parser("heartbeat"); hb.add_argument("task_id")
    ds = sp.add_parser("dispatch"); ds.add_argument("title"); ds.add_argument("--instructions")
    ds.add_argument("--caps", default=""); ds.add_argument("--target"); ds.add_argument("--kind", default="generic")
    st = sp.add_parser("status"); st.add_argument("task_id", nargs="?")
    up = sp.add_parser("upload"); up.add_argument("path")
    w = sp.add_parser("worker"); w.add_argument("--mode", choices=["shell", "echo", "tools"], default="shell")
    w.add_argument("--allow", default=""); w.add_argument("--timeout", type=int, default=600); w.add_argument("--once", action="store_true")
    a = ap.parse_args()
    if not a.hub or not a.token:
        sys.exit("需要 --hub 和 --token（或环境变量 MESH_HUB / MESH_TOKEN）")
    m = Mesh(a.hub, a.token)
    out = None
    if a.cmd == "next":
        t = m.lease(wait=a.wait, lease_seconds=900)
        if not t:
            print("NO_TASK"); return
        print(f"TASK {t['id']}\n标题: {t['title']}\n类型: {t['kind']}\n指令:\n{(t['payload'] or {}).get('instructions', t['payload'])}")
        print(f"\n完成后: python3 mesh_client.py done {t['id']} \"结果\"   (租约 15 分钟，长任务请定期 heartbeat)")
        return
    if a.cmd == "done":
        arts = [m.upload(p) for p in a.file]
        out = m.complete(a.task_id, a.result, status="error" if a.error else "done",
                         error=a.result if a.error else None, artifacts=arts)
    elif a.cmd == "heartbeat":
        out = m.heartbeat(a.task_id, 900)
    elif a.cmd == "dispatch":
        out = m.dispatch(a.title, a.instructions, a.kind, [c for c in a.caps.split(",") if c], a.target)
    elif a.cmd == "status":
        out = m.status(a.task_id)
    elif a.cmd == "upload":
        out = m.upload(a.path)
    elif a.cmd == "worker":
        return worker(m, a.mode, set(x for x in a.allow.split(",") if x), a.timeout, a.once)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
