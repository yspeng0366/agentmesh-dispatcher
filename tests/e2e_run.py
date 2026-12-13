#!/usr/bin/env python3
"""Real end-to-end run, all local processes, no external network needed:
  local test websites (HTTP, HTTPS valid cert, HTTPS expired cert, closed port; tests/site_fixtures.py)
  AgentMesh hub  +  hub tools worker (remote site checks, outbox for alerts)
  SiteRescue uAgent (chat protocol; mailbox build or the single-file hosted build)
  text-stats worker uAgent (second opinion)  +  test-user uAgent
Writes tests/e2e_transcript.txt (or e2e_transcript_hosted.txt with DISPATCHER_IMPL=hosted).
Usage: python tests/e2e_run.py   (needs `pip install uagents` and the openssl CLI)"""
import json, os, secrets, shutil, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "clients"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from mesh_client import Mesh  # noqa
import site_fixtures  # noqa
from uagents_core.identity import Identity  # noqa

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
IMPL = os.environ.get("DISPATCHER_IMPL", "mailbox")
OUT = os.path.join(ROOT, "tests", "e2e_transcript.txt" if IMPL == "mailbox" else "e2e_transcript_hosted.txt")


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def addr(seed):
    return Identity.from_seed(seed, 0).address


def main():
    tmp = tempfile.mkdtemp()
    procs = []
    sites = site_fixtures.start_sites(tmp)
    H, HS, EXP = sites["http"], sites["https"], sites["expired"]
    # test-only seeds, generated fresh per run (never committed)
    seeds = {k: "e2e-" + k + "-" + secrets.token_hex(8) for k in ("dispatcher", "worker", "client", "ghost")}
    ports = {k: free_port() for k in ("hub", "dispatcher", "worker", "client")}
    A = {k: addr(v) for k, v in seeds.items()}
    resolve = {A[k]: f"http://127.0.0.1:{ports[k]}/submit" for k in ("dispatcher", "worker", "client")}
    hub = f"http://127.0.0.1:{ports['hub']}"
    admin_tok = secrets.token_urlsafe(16)
    open(OUT, "w").write(f"AgentMesh SiteRescue - end-to-end transcript ({time.strftime('%Y-%m-%d %H:%M:%S %Z')})\n"
                         f"Real local processes: test websites, hub, hub tools worker, SiteRescue uAgent ({IMPL} build), "
                         "text-stats uAgent, test-user uAgent.\n"
                         f"Planner: {'ASI:One' if os.environ.get('ASI1_API_KEY') else 'rule-based (no ASI1_API_KEY)'}\n"
                         f"Test sites: http={H} https(valid cert)={HS} https(expired cert)={EXP}\n"
                         f"siterescue={A['dispatcher']}\ntext-stats worker={A['worker']}\n"
                         f"ghost (unreachable on purpose)={A['ghost']}\n"
                         "Watch timing is compressed for the test with WATCH_TIME_SCALE=0.01 (5 min -> 3 s).\n\n")
    log = lambda name: open(os.path.join(tmp, name + ".log"), "w")
    try:
        procs.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "hub", "hub.py"), "--host", "127.0.0.1",
                                       "--port", str(ports["hub"]), "--db", f"{tmp}/m.db", "--artifacts", f"{tmp}/art"],
                                      env=dict(os.environ, MESH_ADMIN_TOKEN=admin_tok, MESH_PUBLIC_URL=hub),
                                      stdout=log("hub"), stderr=subprocess.STDOUT))
        for _ in range(50):
            try:
                urllib.request.urlopen(hub + "/healthz", timeout=1); break
            except Exception:
                time.sleep(0.1)
        adm = Mesh(hub, admin_tok)
        disp = adm.req("POST", "/v1/agents", {"id": "siterescue", "caps": ["dispatch"]})
        appr = adm.req("POST", "/v1/agents", {"id": "chat-approver", "caps": ["approve"]})
        wk = adm.req("POST", "/v1/agents", {"id": "tools-worker-1", "caps": ["http", "shell", "outbox", "payments"]})
        outbox = os.path.join(tmp, "outbox.jsonl")
        procs.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "clients", "mesh_client.py"), "worker",
                                       "--mode", "tools", "--allow", "python3,ping", "--timeout", "30"],
                                      env=dict(os.environ, MESH_HUB=hub, MESH_TOKEN=wk["token"], MESH_OUTBOX=outbox,
                                               TLS_CA_FILE=sites["ca"]),
                                      stdout=log("worker"), stderr=subprocess.STDOUT))
        common = dict(os.environ, LOCAL_RESOLVE=json.dumps(resolve), PYTHONUNBUFFERED="1")
        procs.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "agent", "text_stats_agent.py")],
                                      env=dict(common, WORKER_SEED=seeds["worker"], WORKER_PORT=str(ports["worker"]),
                                               AGENT_ENDPOINT=f"http://127.0.0.1:{ports['worker']}/submit"),
                                      stdout=log("stats"), stderr=subprocess.STDOUT, cwd=tmp))
        disp_script = os.path.join(ROOT, "tests", "hosted_harness.py") if IMPL == "hosted" else os.path.join(ROOT, "agent", "dispatcher.py")
        procs.append(subprocess.Popen([sys.executable, disp_script],
                                      env=dict(common, AGENT_SEED=seeds["dispatcher"], AGENT_PORT=str(ports["dispatcher"]),
                                               AGENT_ENDPOINT=f"http://127.0.0.1:{ports['dispatcher']}/submit",
                                               MESH_HUB=hub, MESH_TOKEN=disp["token"], MESH_APPROVER_TOKEN=appr["token"],
                                               STEP_TIMEOUT="40", AGENT_TIMEOUT="6", TICK_SECONDS="1",
                                               TLS_CA_FILE=sites["ca"], WATCH_TIME_SCALE="0.01"),
                                      stdout=log("dispatcher"), stderr=subprocess.STDOUT, cwd=tmp))
        time.sleep(6)
        scen = [
            {"name": "site OK - DNS, HTTP, TLS, keyword, remote check from hub worker, second opinion from another agent",
             "steps": [{"say": f'check {HS}/ for "Welcome" and ask {A["worker"]} for a second opinion'}]},
            {"name": "site down - DNS failure; the second-opinion agent is offline (timeout + retry, still diagnosed)",
             "steps": [{"say": f"my site shop-demo.invalid is down! ask {A['ghost']} for a second opinion"}]},
            {"name": "diagnosis - expired TLS certificate and an HTTP 500 app crash in one message",
             "steps": [{"say": f"check {EXP}/ and {H}/api"}]},
            {"name": "alert drafted, user CONFIRMS -> sent through the hub outbox (hub gate + approver identity)",
             "steps": [{"say": f"my site {H}/gateway is down, alert ops@example.com", "decision": "confirm"}]},
            {"name": "alert drafted, user CANCELS -> nothing is sent",
             "steps": [{"say": f"{H}/maint isn't loading, email ops@example.com", "decision": "cancel"}]},
            {"name": "follow-up: send the last draft, confirmed by clicking the ASI:One review card",
             "steps": [{"say": "send the alert to status@example.com", "decision": "card-confirm"}]},
            {"name": "watch - every 5 minutes (compressed); site goes down; alert in chat; email after confirm; stop",
             "steps": [{"http": H + "/__control?flaky=up"},
                       {"say": f"watch {H}/flaky every 5 minutes and alert ops@example.com"},
                       {"say": "watches"},
                       {"http": H + "/__control?flaky=down"},
                       {"wait": "end", "decision": "confirm"},
                       {"say": f"stop watching {H}/flaky"}]},
        ]
        cl = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "e2e_client.py")],
                            env=dict(common, CLIENT_SEED=seeds["client"], CLIENT_PORT=str(ports["client"]),
                                     DISPATCHER_ADDRESS=A["dispatcher"], SCENARIOS=json.dumps(scen), TRANSCRIPT=OUT),
                            capture_output=True, text=True, timeout=300, cwd=tmp)
        # independent evidence from the hub side + automatic assertions
        tasks = adm.req("GET", "/v1/tasks")["tasks"]
        ev = adm.req("GET", "/v1/events?since=0")["events"]
        sent = [json.loads(l) for l in open(outbox)] if os.path.exists(outbox) else []
        transcript = open(OUT, encoding="utf-8").read()
        checks = {
            "scenario 1 healthy + remote check + second opinion": "localhost looks healthy" in transcript
            and "Confirmed from a second location" in transcript and "Second opinion: text-stats" in transcript,
            "scenario 2 DNS failure diagnosed": "shop-demo.invalid does not resolve (DNS failure)" in transcript
            and "timed out after 6s" in transcript,
            "scenario 3 expired cert + 500 diagnosed": "TLS certificate has EXPIRED" in transcript and "HTTP 500 server error" in transcript,
            "scenario 4/6 emails sent only after confirm": sorted(m["to"] for m in sent) == ["ops@example.com", "ops@example.com", "status@example.com"],
            "scenario 5 cancel sent nothing": "Nothing was sent" in transcript,
            "scenario 7 watch alert": "Watch alert" in transcript and "Stopped watching" in transcript,
            "every send_message hub task approved with chat evidence": all(
                any(e["type"] == "approved" and e["task_id"] == t["id"] and "chat_msg_id" in json.dumps(e["data"])
                    for e in ev) for t in tasks if t["kind"] == "send_message"),
            "client finished all scenarios": cl.returncode == 0 and "all scenarios finished" in transcript,
        }
        with open(OUT, "a", encoding="utf-8") as f:
            f.write("\n=== Hub-side evidence (admin view) ===\n")
            for t in reversed(tasks):
                f.write(f"{t['id']} kind={t['kind']:<12} status={t['status']:<9} worker={t['assigned_to']} attempts={t['attempts']} "
                        f"title={t['title'][:70]!r}\n")
            f.write("\napproval events:\n")
            for e in ev:
                if e["type"] in ("approved", "denied"):
                    f.write(f"  {e['type']} task={e['task_id']} by={e['agent_id']} data={e['data']}\n")
            f.write("\noutbox written by the hub worker (send_alert steps):\n")
            for m in sent:
                f.write(f"  to={m['to']} subject={m['subject']!r}\n    " + str(m["body"]).replace("\n", "\n    ") + "\n")
            f.write("\n=== Automatic checks ===\n")
            for k, v in checks.items():
                f.write(f"{'PASS' if v else 'FAIL'} {k}\n")
            f.write(f"\n{sum(checks.values())}/{len(checks)} checks passed; client exit code: {cl.returncode}\n")
        print(open(OUT, encoding="utf-8").read())
        return 0 if all(checks.values()) else 1
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try: p.wait(5)
            except Exception: p.kill()
        for n in ("dispatcher", "stats", "worker"):
            try:
                shutil.copy(os.path.join(tmp, n + ".log"), os.path.join(ROOT, "tests", f"e2e_{IMPL}_{n}.log"))
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
