#!/usr/bin/env python3
"""Real end-to-end run, all local processes:
  AgentMesh hub  +  hub tools worker (mesh_client.py worker --mode tools)
  AgentMesh Dispatcher uAgent (chat protocol)  +  text-stats worker uAgent  +  test-user uAgent
Writes tests/e2e_transcript.txt.   Usage: python tests/e2e_run.py   (needs `pip install uagents`)"""
import json, os, secrets, shutil, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "clients"))
from mesh_client import Mesh  # noqa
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
    # test-only seeds, generated fresh per run (never committed)
    seeds = {k: "e2e-" + k + "-" + secrets.token_hex(8) for k in ("dispatcher", "worker", "client", "ghost")}
    ports = {k: free_port() for k in ("hub", "dispatcher", "worker", "client")}
    A = {k: addr(v) for k, v in seeds.items()}
    resolve = {A[k]: f"http://127.0.0.1:{ports[k]}/submit" for k in ("dispatcher", "worker", "client")}
    hub = f"http://127.0.0.1:{ports['hub']}"
    admin_tok = secrets.token_urlsafe(16)
    open(OUT, "w").write(f"AgentMesh Dispatcher - end-to-end transcript ({time.strftime('%Y-%m-%d %H:%M:%S %Z')})\n"
                         f"Real local processes: hub, hub tools worker, Dispatcher uAgent ({IMPL} build), text-stats uAgent, test-user uAgent.\n"
                         f"Planner: {'ASI:One' if os.environ.get('ASI1_API_KEY') else 'rule-based fallback (no ASI1_API_KEY)'}\n"
                         f"dispatcher={A['dispatcher']}\ntext-stats worker={A['worker']}\n"
                         f"ghost (unreachable on purpose)={A['ghost']}\n\n")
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
        disp = adm.req("POST", "/v1/agents", {"id": "dispatcher", "caps": ["dispatch"]})
        appr = adm.req("POST", "/v1/agents", {"id": "chat-approver", "caps": ["approve"]})
        wk = adm.req("POST", "/v1/agents", {"id": "tools-worker-1", "caps": ["http", "shell", "outbox", "payments"]})
        outbox = os.path.join(tmp, "outbox.jsonl")
        procs.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "clients", "mesh_client.py"), "worker",
                                       "--mode", "tools", "--allow", "python3", "--timeout", "30"],
                                      env=dict(os.environ, MESH_HUB=hub, MESH_TOKEN=wk["token"], MESH_OUTBOX=outbox),
                                      stdout=log("worker"), stderr=subprocess.STDOUT))
        common = dict(os.environ, LOCAL_RESOLVE=json.dumps(resolve), PYTHONUNBUFFERED="1")
        procs.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "agent", "text_stats_agent.py")],
                                      env=dict(common, WORKER_SEED=seeds["worker"], WORKER_PORT=str(ports["worker"]),
                                               AGENT_ENDPOINT=f"http://127.0.0.1:{ports['worker']}/submit"),
                                      stdout=log("stats"), stderr=subprocess.STDOUT, cwd=tmp))
        impl = os.environ.get("DISPATCHER_IMPL", "mailbox")
        disp_script = os.path.join(ROOT, "tests", "hosted_harness.py") if impl == "hosted" else os.path.join(ROOT, "agent", "dispatcher.py")
        procs.append(subprocess.Popen([sys.executable, disp_script],
                                      env=dict(common, AGENT_SEED=seeds["dispatcher"], AGENT_PORT=str(ports["dispatcher"]),
                                               AGENT_ENDPOINT=f"http://127.0.0.1:{ports['dispatcher']}/submit",
                                               MESH_HUB=hub, MESH_TOKEN=disp["token"], MESH_APPROVER_TOKEN=appr["token"],
                                               STEP_TIMEOUT="40", AGENT_TIMEOUT="6", TICK_SECONDS="1"),
                                      stdout=log("dispatcher"), stderr=subprocess.STDOUT, cwd=tmp))
        time.sleep(6)
        scen = [
            {"name": "happy path - fetch on hub, shell on hub, hire another uAgent, summarize, gated email (user confirms)",
             "text": f"Fetch https://example.com then run `python3 -c \"print(sum(range(101)))\"` then ask {A['worker']} "
                     f"to analyze the page text then summarize everything then email the summary to demo@example.com",
             "decision": "confirm"},
            {"name": "payment gate - user cancels in chat", "text": "Pay 5 USD to alice for the logo design", "decision": "cancel"},
            {"name": "payment gate - user clicks Confirm on the ASI review card (JSON selection)",
             "text": "calculate 19.99*3 then pay 59.97 USD to bob-design", "decision": "card-confirm"},
            {"name": "errors - unreachable URL (hub retry), unreachable agent (timeout + retry), unmappable clause",
             "text": f"Fetch http://127.0.0.1:9/nothing-here then ask {A['ghost']} to say hi then make me a sandwich",
             "decision": None},
        ]
        cl = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "e2e_client.py")],
                            env=dict(common, CLIENT_SEED=seeds["client"], CLIENT_PORT=str(ports["client"]),
                                     DISPATCHER_ADDRESS=A["dispatcher"], SCENARIOS=json.dumps(scen), TRANSCRIPT=OUT),
                            capture_output=True, text=True, timeout=300, cwd=tmp)
        # independent evidence from the hub side
        with open(OUT, "a", encoding="utf-8") as f:
            f.write("\n=== Hub-side evidence (admin view) ===\n")
            tasks = adm.req("GET", "/v1/tasks")["tasks"]
            for t in reversed(tasks):
                f.write(f"{t['id']} kind={t['kind']:<12} status={t['status']:<9} worker={t['assigned_to']} attempts={t['attempts']} "
                        f"title={t['title'][:70]!r}\n")
            ev = adm.req("GET", "/v1/events?since=0")["events"]
            f.write("\napproval events:\n")
            for e in ev:
                if e["type"] in ("approved", "denied"):
                    f.write(f"  {e['type']} task={e['task_id']} by={e['agent_id']} data={e['data']}\n")
            f.write("\noutbox written by the hub worker (send_message step):\n")
            f.write(open(outbox).read() if os.path.exists(outbox) else "  (empty)\n")
            f.write(f"\nclient exit code: {cl.returncode}\n")
        print(open(OUT).read())
        return cl.returncode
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
