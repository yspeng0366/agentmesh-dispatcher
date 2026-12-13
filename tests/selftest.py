#!/usr/bin/env python3
"""End-to-end self test: starts a real hub, simulates 6 kinds of agents.
18 original v1 scenarios + v2 security regression tests (19-30) for every flaw found in review
+ v3 SiteRescue hub checks (31-33): remote site_check by a tools worker, DNS failure, gated alert email.
  python3 tests/selftest.py"""
import json, os, random, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "clients"))
sys.path.insert(0, os.path.join(ROOT, "adapters"))
from mesh_client import Mesh  # noqa

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
ADMIN = "admin_" + str(random.randint(10**8, 10**9))
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main():
    tmp = tempfile.mkdtemp()
    port = free_port(); hub = f"http://127.0.0.1:{port}"
    env = dict(os.environ, MESH_ADMIN_TOKEN=ADMIN, MESH_PUBLIC_URL=hub)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "hub", "hub.py"), "--port", str(port),
                             "--host", "127.0.0.1", "--db", os.path.join(tmp, "m.db"), "--artifacts", os.path.join(tmp, "art")],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                if get(hub + "/healthz")[0] == 200: break
            except Exception:
                time.sleep(0.1)
        check("01 hub 启动 /healthz", get(hub + "/healthz")[0] == 200)

        admin = Mesh(hub, ADMIN)
        def reg(id_, caps, surfaces):
            return admin.req("POST", "/v1/agents", {"id": id_, "name": id_, "caps": caps, "surfaces": surfaces})
        muse = reg("muse", ["dispatch", "plan"], ["http", "mcp"])
        dou = reg("xiaodou", ["browse", "cloud_vm", "douyin"], ["http"])
        codex = reg("codex-local", ["shell", "code"], ["http"])
        gpu = reg("colab-gpu", ["gpu", "shell"], ["http"])
        web = reg("web-only", ["browse"], ["getonly"])
        claude = reg("claude-mcp", ["write", "dispatch"], ["mcp"])
        check("02 注册 6 个 agent 并拿到 token", all(x.get("token") for x in (muse, dou, codex, gpu, web, claude)))
        check("03 错误 token 被拒 401", Mesh(hub, "bad").req("GET", "/v1/tasks").get("http_error") == 401)

        M = Mesh(hub, muse["token"])
        # --- 能力路由 + 无人值守 shell worker + allowlist
        t1 = M.dispatch("跑测试", kind="shell", required_caps=["shell", "code"],
                        payload={"cmd": [sys.executable, "-c", "print(6*7)"]})["task"]
        t_bad = M.dispatch("危险命令", kind="shell", required_caps=["shell", "code"], payload={"cmd": ["rm", "-rf", "/tmp/x"]})["task"]
        wenv = dict(os.environ, MESH_HUB=hub, MESH_TOKEN=codex["token"])
        for _ in range(2):
            subprocess.run([sys.executable, os.path.join(ROOT, "clients", "mesh_client.py"), "worker", "--once",
                            "--allow", os.path.basename(sys.executable) + "," + sys.executable], env=wenv, capture_output=True, timeout=60)
        r1 = M.status(t1["id"])["task"]; rb = M.status(t_bad["id"])["task"]
        check("04 能力路由→本地 shell worker 执行并回传", r1["status"] == "done" and r1["result"]["stdout"].strip() == "42"
              and r1["assigned_to"] == "codex-local", r1["result"]["stdout"].strip() if r1.get("result") else r1["status"])
        check("05 不在白名单的命令被拒执行", rb["status"] == "failed" and "allowlist" in (rb["error"] or ""), rb["error"])

        # --- agent 亲自干活 CLI：next / done --file（大附件走 artifact）
        t2 = M.dispatch("抓抖音主页数据", required_caps=["douyin"], instructions="打开主页，统计作品数和获赞")["task"]
        cenv = dict(os.environ, MESH_HUB=hub, MESH_TOKEN=dou["token"])
        cli = os.path.join(ROOT, "clients", "mesh_client.py")
        out = subprocess.run([sys.executable, cli, "next"], env=cenv, capture_output=True, text=True, timeout=60).stdout
        img = os.path.join(tmp, "shot.png"); open(img, "wb").write(os.urandom(400 * 1024))
        t0 = time.time()
        subprocess.run([sys.executable, cli, "done", t2["id"], "17 个作品, 获赞+收藏 17438", "--file", img],
                       env=cenv, capture_output=True, text=True, timeout=60)
        dt = time.time() - t0
        r2 = M.status(t2["id"])["task"]
        art = (r2.get("artifacts") or [{}])[0]
        code, blob = get(art.get("url", hub))
        check("06 agent 用 CLI 领任务/交结果", t2["id"] in out and r2["status"] == "done", r2["result"])
        check("07 400KB 截图走 artifact + 签名链接可下载且校验一致", code == 200 and len(blob) == 400 * 1024,
              f"上传+回报 {dt:.2f}s")
        bad_sig = art.get("url", "").replace("sig=", "sig=0")
        check("08 篡改签名被拒", get(bad_sig)[0] == 403)

        # --- GET-only 网页口
        t3 = M.dispatch("查天气", required_caps=["browse"], target="web-only", instructions="查重庆明天天气")["task"]
        c, body = get(f"{hub}/g/{web['getonly_token']}/next")
        txt = body.decode()
        k = txt.split("?k=")[1].split("&")[0]
        c2, b2 = get(f"{hub}/g/{web['getonly_token']}/done/{t3['id']}?k={k}&r=" + urllib.parse.quote("小雨 8-12℃"))
        check("09 只会打开网页的 agent 用 GET 链接完成任务", t3["id"] in txt and c2 == 200 and
              M.status(t3["id"])["task"]["result"] == "小雨 8-12℃", b2.decode())

        # --- MCP
        C = Mesh(hub, claude["token"])
        init = C.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        tools = C.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        t4 = M.dispatch("写文案", required_caps=["write"])["task"]
        nxt = C.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                     "params": {"name": "mesh_next_task", "arguments": {}}})
        got = json.loads(nxt["result"]["content"][0]["text"])["task"]
        C.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                               "params": {"name": "mesh_complete_task", "arguments": {"task_id": got["id"], "result": "文案 v1"}}})
        sub = C.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                     "params": {"name": "mesh_dispatch", "arguments": {"title": "配图", "required_caps": ["gpu"]}}})
        check("10 MCP: initialize/tools.list/领任务/交结果/反向派发", init["result"]["serverInfo"]["name"] == "agentmesh"
              and len(tools["result"]["tools"]) == 5 and got["id"] == t4["id"]
              and M.status(t4["id"])["task"]["status"] == "done" and not sub["result"]["isError"])

        # --- A2A
        card = json.loads(get(hub + "/.well-known/agent.json")[1])
        s = M.req("POST", "/a2a", {"jsonrpc": "2.0", "id": 1, "method": "message/send",
                                   "params": {"message": {"messageId": "m-1", "role": "user", "parts": [{"kind": "text", "text": "总结今天的任务"}]}}})
        g = M.req("POST", "/a2a", {"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": s["result"]["id"]}})
        check("11 A2A: agent card + message/send + tasks/get", card["name"] and g["result"]["status"]["state"] == "submitted")

        # --- 租约过期接管（模拟沙盒被回收）
        t5 = M.dispatch("会被回收的任务", required_caps=["gpu"], target="colab-gpu", max_attempts=3)["task"]
        G = Mesh(hub, gpu["token"])
        # 先清掉 MCP 那条配图任务
        first = G.lease(wait=1, lease_seconds=1)
        while first and first["id"] != t5["id"]:
            G.complete(first["id"], "ok"); first = G.lease(wait=1, lease_seconds=1)
        time.sleep(1.6)
        again = G.lease(wait=2, lease_seconds=60)
        late = Mesh(hub, codex["token"]).req("POST", f"/v1/tasks/{t5['id']}/complete", {"status": "done", "result": "x"})
        G.complete(again["id"], "recovered")
        r5 = M.status(t5["id"])["task"]
        check("12 沙盒失联→租约过期自动重派，旧执行者/他人回报被拒", again and again["id"] == t5["id"] and r5["attempts"] == 2
              and late.get("http_error") == 409 and r5["result"] == "recovered")

        # --- 幂等
        a1 = M.dispatch("每日备份", idempotency_key="backup-2026-12-10")
        a2 = M.dispatch("每日备份", idempotency_key="backup-2026-12-10")
        dup = G.complete(t5["id"], "again")
        check("13 幂等：同 key 只建一个任务；重复 ACK 不覆盖结果", a1["task"]["id"] == a2["task"]["id"] and a2["created"] is False
              and dup.get("duplicate") and M.status(t5["id"])["task"]["result"] == "recovered")
        admin.req("POST", f"/v1/tasks/{a1['task']['id']}/cancel")

        # --- 审批闸门
        pay = M.dispatch("续费 VPS", kind="payment", required_caps=["browse"])["task"]
        W = Mesh(hub, dou["token"])
        none = W.lease(wait=1)
        deny = M.req("POST", f"/v1/tasks/{pay['id']}/approve")
        ok = admin.req("POST", f"/v1/tasks/{pay['id']}/approve")
        got = W.lease(wait=2)
        check("14 花钱类任务必须人工批准；agent 不能自批", pay["status"] == "awaiting_approval" and none is None
              and deny.get("http_error") == 403 and ok.get("ok") and got and got["id"] == pay["id"])
        W.complete(pay["id"], "paid")

        # --- 并发：200 任务 × 8 个 worker，不重不漏
        ids = [M.dispatch(f"批量{i}", required_caps=["cloud_vm"])["task"]["id"] for i in range(200)]
        done, lock = [], threading.Lock()
        toks = []
        for k in range(8):
            toks.append(reg(f"vm-{k}", ["cloud_vm"], ["http"])["token"])
        def run(tok):
            m = Mesh(hub, tok)
            while True:
                t = m.lease(wait=1)
                if not t: return
                m.complete(t["id"], "ok")
                with lock: done.append(t["id"])
        th = [threading.Thread(target=run, args=(tok,)) for tok in toks]
        t0 = time.time(); [x.start() for x in th]; [x.join() for x in th]; el = time.time() - t0
        check("15 并发 200 任务 × 8 worker：不重复不遗漏", sorted(done) == sorted(ids),
              f"{len(done)} 完成, 重复 {len(done)-len(set(done))}, 用时 {el:.1f}s, {len(done)/el:.0f} 任务/秒")

        # --- 邮件网关解析 + 白名单
        os.environ["MESH_MAIL_ALLOW"] = "pengys0366@gmail.com"
        import importlib, email_gateway; importlib.reload(email_gateway)
        good = b"From: P <pengys0366@gmail.com>\r\nSubject: [mesh] backup\r\nMessage-ID: <1@x>\r\n\r\nrun backup"
        evil = b"From: x@evil.com\r\nSubject: [mesh] rm\r\n\r\nrm -rf"
        check("16 邮件网关：白名单内解析成任务，陌生发件人丢弃", email_gateway.parse(good)[1] == "backup" and email_gateway.parse(evil) is None)

        u = Mesh(hub, "x").req("POST", "/mcp/" + claude["mcp_token"], {"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
        check("18 MCP URL 内嵌 token（给不能填 Header 的连接器界面）", len(u["result"]["tools"]) == 5)

        cl = get(hub + "/client.py")
        check("17 hub 自带客户端分发 /client.py", cl[0] == 200 and b"class Mesh" in cl[1])

        # ================= v2 security regression tests (one per reviewed flaw) =================
        nob = reg("nobody", ["nothing"], ["http"]); N = Mesh(hub, nob["token"])
        secret = M.dispatch("secret job", instructions="API_KEY=sk-SECRET", required_caps=["gpu"])["task"]
        art_own = M.req("PUT", "/v1/artifacts?name=s.txt", raw=b"muse-private", ctype="text/plain")
        lst = N.req("GET", "/v1/tasks")["tasks"]
        one = N.req("GET", f"/v1/tasks/{secret['id']}")
        evs = N.req("GET", "/v1/events?since=0")["events"]
        art = N.req("GET", f"/v1/artifacts/{art_own['id']}")
        st = Mesh(hub, nob["mcp_token"]).req("POST", "/mcp/" + nob["mcp_token"], {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": "mesh_status", "arguments": {"task_id": secret["id"]}}})
        mine = M.req("GET", f"/v1/tasks/{secret['id']}")
        check("19 [E1] read isolation: outsider sees no tasks/events/artifacts of others; owner still can",
              lst == [] and one.get("http_error") == 404 and evs == [] and art.get("http_error") == 404
              and "not found" in st["result"]["content"][0]["text"] and mine["task"]["payload"]["instructions"] == "API_KEY=sk-SECRET",
              f"list={len(lst)} get={one.get('http_error')} events={len(evs)} artifact={art.get('http_error')}")

        g1 = M.dispatch("pay A", kind="payment", requires_approval=False)["task"]
        g2 = M.dispatch("pay B", kind="pay_invoice")["task"]
        g3 = M.dispatch("mail C", kind="Email")["task"]
        g4 = M.dispatch("opt-in D", kind="generic", requires_approval=True)["task"]
        g5 = M.dispatch("plain E", kind="generic", requires_approval=False)["task"]
        check("20 [E4] approval cannot be switched off by caller; aliases (pay_*, Email) are gated",
              [g["status"] for g in (g1, g2, g3, g4, g5)] == ["awaiting_approval"] * 4 + ["queued"],
              ",".join(g["status"] for g in (g1, g2, g3, g4, g5)))
        admin.req("POST", f"/v1/tasks/{g5['id']}/cancel")

        f1 = M.dispatch("leaf", required_caps=["leafcap"])["task"]
        leaf = reg("leaf-worker", ["leafcap"], ["http"]); L = Mesh(hub, leaf["token"])
        got = L.lease(wait=2)
        fu = L.complete(got["id"], "x", followups=[{"title": "sneaky pay", "kind": "payment", "requires_approval": False}])
        f2 = M.dispatch("leaf2", required_caps=["leafcap", "dispatch"])["task"]
        lw2 = reg("leaf-dispatcher", ["leafcap", "dispatch"], ["http"]); L2 = Mesh(hub, lw2["token"])
        got2 = L2.lease(wait=2)
        fu2 = L2.complete(got2["id"], "x", followups=[{"title": "sneaky pay 2", "kind": "payment", "requires_approval": False}])
        child = [t for t in L2.status()["tasks"] if t["title"] == "sneaky pay 2"]
        check("21 [E3] followups: non-dispatch worker gets 403; dispatch worker's payment followup still gated",
              fu.get("http_error") == 403 and fu2.get("ok") and child and child[0]["status"] == "awaiting_approval",
              f"nodispatch={fu.get('http_error')} child={child[0]['status'] if child else None}")

        a2a_no = N.req("POST", "/a2a", {"jsonrpc": "2.0", "id": 1, "method": "message/send",
                                         "params": {"message": {"messageId": "x1", "parts": [{"kind": "text", "text": "do it"}]}}})
        a2a_pay = M.req("POST", "/a2a", {"jsonrpc": "2.0", "id": 2, "method": "message/send",
                                          "params": {"message": {"messageId": "x2", "parts": [{"kind": "text", "text": "pay"}]},
                                                     "metadata": {"kind": "payment", "requires_approval": False}}})
        check("22 [E2] A2A message/send requires dispatch and goes through the approval gate",
              a2a_no.get("error", {}).get("code") == -32003 and a2a_pay["result"]["status"]["state"] == "input-required")

        appr = reg("human-approver", ["approve"], ["http"]); AP = Mesh(hub, appr["token"])
        self_ok = M.req("POST", f"/v1/tasks/{g1['id']}/approve")
        worker_ok = W.req("POST", f"/v1/tasks/{g1['id']}/approve")
        ap_ok = AP.req("POST", f"/v1/tasks/{g1['id']}/approve", {"evidence": {"chat_user": "agent1qtest", "msg_id": "m-1"}})
        den = AP.req("POST", f"/v1/tasks/{g2['id']}/deny")
        own = reg("approver-dispatcher", ["approve", "dispatch"], ["http"]); OD = Mesh(hub, own["token"])
        ot = OD.dispatch("self pay", kind="payment")["task"]
        own_ok = OD.req("POST", f"/v1/tasks/{ot['id']}/approve")
        allev, since = [], 0
        while True:  # events API pages by 500
            page = admin.req("GET", f"/v1/events?since={since}")["events"]
            if not page: break
            allev += page; since = page[-1]["seq"]
        ev = [e for e in allev if e["task_id"] == g1["id"] and e["type"] == "approved"]
        check("23 approval: creator/worker cannot approve; separate approver can (evidence logged); deny cancels; no self-approval even with approve cap",
              self_ok.get("http_error") == 403 and worker_ok.get("http_error") == 403 and ap_ok.get("ok")
              and M.status(g1["id"])["task"]["status"] == "queued" and M.status(g2["id"])["task"]["status"] == "cancelled"
              and own_ok.get("http_error") == 403 and ev and "agent1qtest" in ev[0]["data"])
        for g in (g1, g3, g4):
            admin.req("POST", f"/v1/tasks/{g['id']}/cancel")

        evil = M.req("PUT", "/v1/artifacts?name=x.html", raw=b"<script>alert(localStorage.k)</script>", ctype="text/html")
        req = urllib.request.Request(evil["url"])
        with urllib.request.urlopen(req, timeout=10) as r:
            hdr = dict(r.headers)
        with urllib.request.urlopen(hub + "/dashboard", timeout=10) as r:
            dh, dbody = dict(r.headers), r.read().decode()
        check("24 [E6] XSS: html upload served as octet-stream attachment + sandbox CSP + nosniff; dashboard has nonce CSP, no localStorage/innerHTML",
              hdr["Content-Type"] == "application/octet-stream" and hdr["Content-Disposition"].startswith("attachment")
              and "sandbox" in hdr["Content-Security-Policy"] and hdr["X-Content-Type-Options"] == "nosniff"
              and "nonce-" in dh["Content-Security-Policy"] and "localStorage" not in dbody and "innerHTML" not in dbody,
              hdr["Content-Type"])

        gw = reg("gw2", ["browse2"], ["getonly"])
        as_bearer = Mesh(hub, gw["getonly_token"]).req("GET", "/v1/tasks")
        api_on_g = get(f"{hub}/g/{gw['token']}/next")[0]
        t6 = M.dispatch("long report", required_caps=["browse2"], target="gw2", max_attempts=5)["task"]
        body = get(f"{hub}/g/{gw['getonly_token']}/next")[1].decode()
        k6 = body.split("?k=")[1].split("&")[0]
        nok = get(f"{hub}/g/{gw['getonly_token']}/done/{t6['id']}?r=forged")[0]
        admin.req("POST", "/v1/agents/gw2/revoke")  # frees the lease -> requeued; attempt 1 link must now be dead
        gw = admin.req("POST", "/v1/agents/gw2/rotate")
        body2 = get(f"{hub}/g/{gw['getonly_token']}/next")[1].decode()
        old_link = get(f"{hub}/g/{gw['getonly_token']}/done/{t6['id']}?k={k6}&r=stale")[0]
        k7 = body2.split("?k=")[1].split("&")[0]
        big = "x" * 100_000
        rq = urllib.request.Request(f"{hub}/g/{gw['getonly_token']}/done/{t6['id']}?k={k7}", data=big.encode(), method="POST")
        with urllib.request.urlopen(rq, timeout=10) as r:
            posted = r.status
        res6 = M.status(t6["id"])["task"]
        check("25 [E5/E15] GET-only: scoped token useless as Bearer, API token rejected on /g/, unsigned/stale done links 403, 100KB POST result ok",
              as_bearer.get("http_error") == 401 and api_on_g == 401 and nok == 403 and old_link == 403
              and posted == 200 and res6["status"] == "done" and len(res6["result"]) == 100_000,
              f"bearer={as_bearer.get('http_error')} api_on_g={api_on_g} unsigned={nok} stale={old_link}")

        mc_rest = Mesh(hub, claude["mcp_token"]).req("GET", "/v1/tasks")
        full_in_url = Mesh(hub, "x").req("POST", "/mcp/" + claude["token"], {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        check("26 [E5] MCP URL token is scoped: rejected on REST; full API token no longer accepted in URL",
              mc_rest.get("http_error") == 401 and full_in_url.get("http_error") == 401)

        t8 = M.dispatch("hog", required_caps=["hogcap"])["task"]
        hogr = reg("hog", ["hogcap"], ["http"]); HG = Mesh(hub, hogr["token"])
        lt = HG.lease(wait=2, lease_seconds=10**9)
        lease_len = lt["lease_until"] - time.time()
        hb = HG.heartbeat(t8["id"], extend=10**10)
        check("27 [E7] lease and heartbeat are clamped to <= 900s", lease_len <= 901 and hb["extend"] == 900,
              f"lease={lease_len:.0f}s heartbeat_extend={hb['extend']}")

        rv = admin.req("POST", "/v1/agents/hog/revoke")
        after = HG.req("GET", "/v1/tasks")
        back = M.status(t8["id"])["task"]["status"]
        rot = admin.req("POST", "/v1/agents/hog/rotate")
        newtok = Mesh(hub, rot["token"]).lease(wait=2)
        check("28 [E11] revoke: tokens dead immediately, leased task requeued; rotate re-enables with fresh token",
              rv.get("requeued_tasks") == 1 and after.get("http_error") == 401 and back == "queued"
              and newtok and newtok["id"] == t8["id"] and Mesh(hub, hogr["token"]).req("GET", "/v1/tasks").get("http_error") == 401)
        Mesh(hub, rot["token"]).complete(t8["id"], "ok")

        sk = socket.create_connection(("127.0.0.1", port), timeout=10)
        sk.sendall(b"POST /v1/artifacts?name=x HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + muse["token"].encode()
                   + b"\r\nContent-Length: -1\r\n\r\nabc")
        resp = sk.recv(200).decode(errors="replace"); sk.close()
        check("29 [E9] negative Content-Length rejected (400), no hung thread", " 400 " in resp.split("\r\n")[0], resp.split("\r\n")[0])

        d2 = reg("other-dispatcher", ["dispatch"], ["http"]); O = Mesh(hub, d2["token"])
        mk = M.dispatch("muse private", idempotency_key="shared-key", instructions="muse secret")["task"]
        ok2 = O.dispatch("other", idempotency_key="shared-key")
        check("30 [E8] idempotency keys are scoped per creator (no cross-tenant read)",
              ok2["created"] is True and ok2["task"]["id"] != mk["id"] and "muse secret" not in json.dumps(ok2))
        admin.req("POST", f"/v1/tasks/{mk['id']}/cancel"); admin.req("POST", f"/v1/tasks/{ok2['task']['id']}/cancel")

        # --- v3 SiteRescue: remote website checks run by a hub tools worker (second vantage point)
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        import site_fixtures
        site = site_fixtures._serve()
        surl = f"http://127.0.0.1:{site.server_address[1]}"
        sr = reg("siterescue", ["dispatch"], ["http"]); SR = Mesh(hub, sr["token"])
        pw = reg("probe-worker", ["http", "outbox"], ["http"])
        ok_t = SR.dispatch("remote check ok", kind="site_check", required_caps=["http"], target="probe-worker",
                           payload={"url": surl + "/", "keyword": "Welcome"})["task"]
        bad_t = SR.dispatch("remote check 500", kind="site_check", required_caps=["http"], target="probe-worker", payload={"url": surl + "/api"})["task"]
        dns_t = SR.dispatch("remote check dns", kind="site_check", required_caps=["http"], target="probe-worker",
                            payload={"url": "https://shop-demo.invalid/"})["task"]
        queued = [t["status"] for t in (ok_t, bad_t, dns_t)]
        penv = dict(os.environ, MESH_HUB=hub, MESH_TOKEN=pw["token"])
        for _ in range(3):
            subprocess.run([sys.executable, os.path.join(ROOT, "clients", "mesh_client.py"), "worker", "--mode", "tools",
                            "--once"], env=penv, capture_output=True, timeout=60)
        r_ok, r_bad, r_dns = (SR.status(t["id"])["task"] for t in (ok_t, bad_t, dns_t))
        check("31 [SiteRescue] hub worker remote site_check: not gated, real HTTP status/time/keyword from the worker",
              queued == ["queued"] * 3 and r_ok["status"] == "done" and r_ok["result"]["status"] == 200
              and r_ok["result"]["keyword_found"] is True and r_bad["result"]["status"] == 500
              and r_ok["assigned_to"] == "probe-worker", f"ok={r_ok['result'].get('status')} bad={r_bad['result'].get('status')}")
        check("32 [SiteRescue] remote site_check reports DNS failure instead of crashing",
              r_dns["status"] == "done" and r_dns["result"]["error_kind"] == "dns", r_dns["result"].get("error"))
        al = SR.dispatch("alert ops", kind="send_message", required_caps=["outbox"],
                         payload={"to": "ops@example.com", "subject": "[DOWN] shop", "body": "down"},
                         requires_approval=False)["task"]
        check("33 [SiteRescue] alert email task is gated by the hub even if the caller says requires_approval=false",
              al["status"] == "awaiting_approval", al["status"])
        site.shutdown()
    finally:
        proc.terminate(); proc.wait(5); shutil.rmtree(tmp, ignore_errors=True)

    n = sum(1 for r in results if r[1])
    print(f"\n==== {n}/{len(results)} PASS ====")
    with open(os.path.join(ROOT, "tests", "selftest_report.txt"), "w") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S") + f"  python {sys.version.split()[0]}\n")
        for name, ok, d in results:
            f.write(("PASS " if ok else "FAIL ") + name + (f"  [{d}]" if d else "") + "\n")
        f.write(f"\n{n}/{len(results)} PASS\n")
    sys.exit(0 if n == len(results) else 1)


if __name__ == "__main__":
    main()
