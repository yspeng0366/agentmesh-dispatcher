#!/usr/bin/env python3
"""
AgentMesh Hub —— 云端多 Agent 协作总线（参考实现，零依赖，仅用 Python 标准库）

设计要点：
  * 所有 agent 只需要"出站 HTTPS"能力就能接入，不需要在别人的沙盒里装 Tailscale / 开端口。
  * 五种接入面，覆盖市面上能力不同的云端 agent：
      L1 HTTP 长轮询 Worker（能跑代码的沙盒：豆包云电脑、Manus、ChatGPT Agent/Codex、Colab……）
      L2 MCP（Streamable HTTP, JSON-RPC）：支持远程 MCP 连接器的 agent（Claude、ChatGPT 开发者模式、Cursor……）
      L3 GET-only 网页口：只能"打开网页"的 agent（只有浏览/抓取能力）
      L4 A2A：讲 Google Agent2Agent 协议的 agent
      L5 邮件网关（adapters/email_gateway.py）：只会收发邮件的 agent
  * 任务带租约(lease)+心跳+幂等键+重试上限，沙盒被回收也不丢任务。
  * 大文件走 artifact 存储 + 带签名的临时 URL，不再把图片塞进 JSON。
  * 花钱/对外发消息/删数据等动作走审批闸门（awaiting_approval）。

运行：
  MESH_ADMIN_TOKEN=换成长随机串 python3 hub.py --port 8787 --db mesh.db
"""
import argparse, base64, hashlib, hmac, json, os, secrets, sqlite3, threading, time, urllib.parse, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2.0.0-shipmas"
ADMIN_TOKEN = os.environ.get("MESH_ADMIN_TOKEN", "")
SIGN_KEY = os.environ.get("MESH_SIGN_KEY", "") or secrets.token_hex(32)
DB_PATH = "mesh.db"
ART_DIR = "artifacts"
PUBLIC_URL = os.environ.get("MESH_PUBLIC_URL", "")
DEFAULT_LEASE = 120          # 秒
MIN_LEASE, MAX_LEASE = 1, 900  # v2: lease / heartbeat extension is clamped (was unbounded, E7)
MAX_LONGPOLL = 25            # 秒，低于大多数网关 30s 超时
MAX_BODY = 50 * 1024 * 1024  # 50MB
APPROVAL_KINDS = {"payment", "send_message", "delete_data", "publish"}
# v2: approval is decided by the hub, never by the caller (E3/E4). Any kind that *looks* like money,
# outbound communication or destruction is gated, including aliases like "pay", "email", "wipe".
APPROVAL_PREFIXES = ("pay", "purchase", "buy", "transfer", "refund", "tip", "donat", "checkout",
                     "send", "email", "mail", "message", "notify", "post", "publish", "tweet", "sms",
                     "delete", "wipe", "drop", "destroy", "remove")
SAFE_INLINE_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf",
                    "text/plain", "application/json"}


def needs_approval(kind, requested=None):
    k = (kind or "").strip().lower().replace("-", "_")
    if k in APPROVAL_KINDS or any(k.startswith(p) for p in APPROVAL_PREFIXES):
        return True  # caller cannot switch this off
    return bool(requested is True)


def clamp_lease(v, default=DEFAULT_LEASE):
    try:
        v = float(v)
    except (TypeError, ValueError):
        v = default
    if v != v:  # NaN
        v = default
    return int(min(max(v, MIN_LEASE), MAX_LEASE))
_lease_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(
  id TEXT PRIMARY KEY, name TEXT, token_hash TEXT UNIQUE, caps TEXT, surfaces TEXT,
  meta TEXT, created REAL, last_seen REAL, enabled INTEGER DEFAULT 1,
  getonly_hash TEXT, mcp_hash TEXT, revoked REAL);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, kind TEXT, title TEXT, payload TEXT, required_caps TEXT,
  target TEXT, priority INTEGER DEFAULT 0, status TEXT, assigned_to TEXT,
  lease_until REAL, attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3,
  idem_key TEXT UNIQUE, result TEXT, error TEXT, artifacts TEXT, parent_id TEXT,
  created_by TEXT, created REAL, updated REAL, not_before REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status, priority, created);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, agent_id TEXT, type TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY, sha256 TEXT, size INTEGER, mime TEXT, name TEXT, owner TEXT, created REAL);
"""


def now():
    return time.time()


def h(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def db():
    c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    return c


def init_db():
    c = db()
    c.executescript(SCHEMA)
    for col in ("getonly_hash TEXT", "mcp_hash TEXT", "revoked REAL"):  # migrate v1 databases
        try:
            c.execute("ALTER TABLE agents ADD COLUMN " + col)
        except sqlite3.OperationalError:
            pass
    c.close()
    os.makedirs(ART_DIR, exist_ok=True)


def log_event(c, task_id, agent_id, typ, data=None):
    c.execute("INSERT INTO events(ts,task_id,agent_id,type,data) VALUES(?,?,?,?,?)",
              (now(), task_id, agent_id, typ, json.dumps(data or {}, ensure_ascii=False)))


def row_task(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("payload", "required_caps", "result", "artifacts"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


def can_see(agent, r):
    """v2 read isolation (E1): an agent sees only tasks it created or is/was assigned."""
    if r is None:
        return False
    if is_admin(agent):
        return True
    return r["created_by"] == agent["id"] or r["assigned_to"] == agent["id"]


VISIBLE_SQL = "(created_by=? OR assigned_to=?)"


# ---------------------------------------------------------------- 核心逻辑
def reap(c):
    """租约过期的任务：退回队列或判失败（沙盒被回收、agent 掉线时兜底）。"""
    t = now()
    for r in c.execute("SELECT id,attempts,max_attempts,assigned_to FROM tasks WHERE status='leased' AND lease_until<?", (t,)).fetchall():
        if r["attempts"] >= r["max_attempts"]:
            c.execute("UPDATE tasks SET status='failed',error='lease expired, max attempts reached',updated=? WHERE id=?", (t, r["id"]))
            log_event(c, r["id"], r["assigned_to"], "failed", {"reason": "lease_expired_max"})
        else:
            c.execute("UPDATE tasks SET status='queued',assigned_to=NULL,lease_until=NULL,updated=? WHERE id=?", (t, r["id"]))
            log_event(c, r["id"], r["assigned_to"], "requeued", {"reason": "lease_expired"})


class Forbidden(Exception):
    pass


def agent_caps(agent):
    try:
        return set(json.loads(agent.get("caps") or "[]"))
    except Exception:
        return set()


def is_admin(agent):
    return agent is not None and agent.get("id") == "admin"


def can_dispatch(agent):
    return is_admin(agent) or "dispatch" in agent_caps(agent)


def create_task(c, body, creator):
    """Single choke point for task creation (REST, MCP, A2A, followups all come through here)."""
    if isinstance(creator, str):  # internal callers may still pass an id; only "admin" is allowed that way
        creator = {"id": creator, "caps": json.dumps(["dispatch"] if creator == "admin" else [])}
    if not can_dispatch(creator):
        raise Forbidden("need dispatch capability")
    created_by = creator["id"]
    kind = str(body.get("kind", "generic"))
    idem = body.get("idempotency_key")
    if idem:
        idem = f"{created_by}:{idem}"  # v2: idempotency keys are scoped per creator (E8)
        ex = c.execute("SELECT * FROM tasks WHERE idem_key=?", (idem,)).fetchone()
        if ex:
            return row_task(ex), False
    tid = "t_" + uuid.uuid4().hex[:12]
    needs = needs_approval(kind, body.get("requires_approval"))
    status = "awaiting_approval" if needs else "queued"
    t = now()
    c.execute("""INSERT INTO tasks(id,kind,title,payload,required_caps,target,priority,status,max_attempts,
                 idem_key,parent_id,created_by,created,updated,not_before) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (tid, kind, body.get("title", kind), json.dumps(body.get("payload", {}), ensure_ascii=False),
               json.dumps(body.get("required_caps", [])), body.get("target"), int(body.get("priority", 0)),
               status, min(max(int(body.get("max_attempts", 3)), 1), 10), idem, body.get("parent_id"), created_by, t, t,
               float(body.get("not_before", 0))))
    log_event(c, tid, created_by, "created", {"status": status})
    return row_task(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()), True


def try_lease(agent, lease_seconds):
    caps = set(json.loads(agent["caps"] or "[]"))
    with _lease_lock:
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")
            reap(c)
            t = now()
            rows = c.execute("""SELECT * FROM tasks WHERE status='queued' AND not_before<=?
                                AND (target IS NULL OR target=? OR target=?)
                                ORDER BY priority DESC, created ASC LIMIT 200""",
                             (t, agent["id"], agent["name"])).fetchall()
            for r in rows:
                need = set(json.loads(r["required_caps"] or "[]"))
                if need <= caps:
                    c.execute("""UPDATE tasks SET status='leased',assigned_to=?,lease_until=?,attempts=attempts+1,updated=?
                                 WHERE id=?""", (agent["id"], t + lease_seconds, t, r["id"]))
                    log_event(c, r["id"], agent["id"], "leased", {"lease": lease_seconds})
                    c.execute("COMMIT")
                    return row_task(c.execute("SELECT * FROM tasks WHERE id=?", (r["id"],)).fetchone())
            c.execute("COMMIT")
            return None
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            c.close()


def lease_wait(agent, wait, lease_seconds):
    deadline = now() + min(max(wait, 0), MAX_LONGPOLL)
    while True:
        task = try_lease(agent, lease_seconds)
        if task or now() >= deadline:
            return task
        time.sleep(0.4)


def complete_task(c, agent, tid, body):
    r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not r:
        return 404, {"error": "no such task"}
    if r["status"] in ("done", "failed", "cancelled"):
        # 幂等：重复回报同一结果直接返回已有状态（解决"ACK 丢了重发"）
        return 200, {"ok": True, "duplicate": True, "task": row_task(r)}
    if r["assigned_to"] != agent["id"] and agent["id"] != "admin":
        return 409, {"error": "task is leased by another agent", "assigned_to": r["assigned_to"]}
    if r["status"] != "leased" and agent["id"] != "admin":
        return 409, {"error": f"task is {r['status']}, not leased"}
    ok = body.get("status", "done") == "done"
    t = now()
    new_status = "done" if ok else ("queued" if body.get("retry") and r["attempts"] < r["max_attempts"] else "failed")
    followups = body.get("followups") or []
    if followups and not can_dispatch(agent):
        return 403, {"error": "followups need dispatch capability"}
    c.execute("UPDATE tasks SET status=?,result=?,error=?,artifacts=?,updated=?,lease_until=NULL,assigned_to=? WHERE id=?",
              (new_status, json.dumps(body.get("result"), ensure_ascii=False), body.get("error"),
               json.dumps(body.get("artifacts", [])), t,
               None if new_status == "queued" else r["assigned_to"], tid))
    log_event(c, tid, agent["id"], "completed" if ok else "errored", {"error": body.get("error")})
    # 子任务可以声明"完成后自动派发后续任务"(简单工作流)
    for nxt in followups:
        nxt = dict(nxt)
        nxt.setdefault("parent_id", tid)
        create_task(c, nxt, agent)  # same approval rules as any other task
    return 200, {"ok": True, "task": row_task(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())}


def heartbeat(c, agent, tid, extend):
    r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not r or r["assigned_to"] != agent["id"] or r["status"] != "leased":
        return 409, {"error": "not your active lease"}
    extend = clamp_lease(extend)
    c.execute("UPDATE tasks SET lease_until=?,updated=? WHERE id=?", (now() + extend, now(), tid))
    return 200, {"ok": True, "lease_until": now() + extend, "extend": extend}


def sign_url(path, ttl=3600):
    exp = int(now() + ttl)
    sig = hmac.new(SIGN_KEY.encode(), f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{path}?exp={exp}&sig={sig}"


def check_sig(path, qs):
    try:
        exp = int(qs.get("exp", ["0"])[0])
        sig = qs.get("sig", [""])[0]
    except ValueError:
        return False
    if exp < now():
        return False
    good = hmac.new(SIGN_KEY.encode(), f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(good, sig)


def save_artifact(data, mime, name, owner):
    aid = "a_" + uuid.uuid4().hex[:12]
    with open(os.path.join(ART_DIR, aid), "wb") as f:
        f.write(data)
    c = db()
    c.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
              (aid, hashlib.sha256(data).hexdigest(), len(data), mime, name, owner, now()))
    c.close()
    return {"id": aid, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "url": (PUBLIC_URL + sign_url(f"/v1/artifacts/{aid}"))}


# ---------------------------------------------------------------- MCP（Streamable HTTP, JSON-RPC 2.0）
MCP_TOOLS = [
    {"name": "mesh_next_task", "description": "领取一个分配给我的任务（没有就返回空）。领到后在租约内完成并调用 mesh_complete_task。",
     "inputSchema": {"type": "object", "properties": {"wait_seconds": {"type": "integer", "default": 0}}}},
    {"name": "mesh_complete_task", "description": "回报任务结果。status=done 或 error。",
     "inputSchema": {"type": "object", "required": ["task_id"], "properties": {
         "task_id": {"type": "string"}, "status": {"type": "string", "enum": ["done", "error"]},
         "result": {"type": "string"}, "error": {"type": "string"}}}},
    {"name": "mesh_dispatch", "description": "派发任务给网络里的其他 agent（需要 dispatch 能力）。",
     "inputSchema": {"type": "object", "required": ["title"], "properties": {
         "title": {"type": "string"}, "kind": {"type": "string"}, "instructions": {"type": "string"},
         "required_caps": {"type": "array", "items": {"type": "string"}}, "target": {"type": "string"}}}},
    {"name": "mesh_status", "description": "查看任务状态/结果，或列出最近任务。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}}},
    {"name": "mesh_upload_text", "description": "把一段文本/代码存成 artifact，返回带签名的下载链接。",
     "inputSchema": {"type": "object", "required": ["name", "content"], "properties": {
         "name": {"type": "string"}, "content": {"type": "string"}}}},
]


def mcp_call(agent, name, args):
    c = db()
    try:
        if name == "mesh_next_task":
            t = lease_wait(agent, int(args.get("wait_seconds", 0) or 0), DEFAULT_LEASE)
            return {"task": t} if t else {"task": None, "note": "暂无任务"}
        if name == "mesh_complete_task":
            code, out = complete_task(c, agent, args["task_id"],
                                      {"status": "done" if args.get("status", "done") == "done" else "error",
                                       "result": args.get("result"), "error": args.get("error")})
            return out
        if name == "mesh_dispatch":
            try:
                t, _ = create_task(c, {"title": args["title"], "kind": args.get("kind", "generic"),
                                       "payload": {"instructions": args.get("instructions", args["title"])},
                                       "required_caps": args.get("required_caps", []), "target": args.get("target")},
                                   agent)
            except Forbidden as e:
                return {"error": str(e)}
            return {"task": t}
        if name == "mesh_status":
            if args.get("task_id"):
                r = c.execute("SELECT * FROM tasks WHERE id=?", (args["task_id"],)).fetchone()
                return {"task": row_task(r)} if can_see(agent, r) else {"error": "not found"}
            if is_admin(agent):
                rows = c.execute("SELECT id,title,status,assigned_to,updated FROM tasks ORDER BY updated DESC LIMIT 20")
            else:
                rows = c.execute("SELECT id,title,status,assigned_to,updated FROM tasks WHERE " + VISIBLE_SQL +
                                 " ORDER BY updated DESC LIMIT 20", (agent["id"], agent["id"]))
            return {"tasks": [row_task(r) for r in rows]}
        if name == "mesh_upload_text":
            return save_artifact(args["content"].encode(), "text/plain", args["name"], agent["id"])
        return {"error": f"unknown tool {name}"}
    finally:
        c.close()


def handle_mcp(agent, msg):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        res = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
               "capabilities": {"tools": {"listChanged": False}},
               "serverInfo": {"name": "agentmesh", "version": VERSION}}
    elif method == "tools/list":
        res = {"tools": MCP_TOOLS}
    elif method == "tools/call":
        out = mcp_call(agent, params.get("name"), params.get("arguments") or {})
        res = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
               "isError": "error" in out}
    elif method == "ping":
        res = {}
    elif method and method.startswith("notifications/"):
        return None
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


# ---------------------------------------------------------------- A2A（最小子集：message/send、tasks/get）
def agent_card():
    return {"name": "AgentMesh Hub", "description": "多 agent 任务总线：把消息转成任务派给合适的 agent",
            "url": (PUBLIC_URL or "") + "/a2a", "version": VERSION, "protocolVersion": "0.3.0",
            "capabilities": {"streaming": False}, "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [{"id": "dispatch", "name": "dispatch", "description": "把请求作为任务派发到网络", "tags": ["router"]}]}


def a2a_state(s):
    return {"queued": "submitted", "awaiting_approval": "input-required", "leased": "working",
            "done": "completed", "failed": "failed", "cancelled": "canceled"}.get(s, "unknown")


def handle_a2a(agent, msg):
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    c = db()
    try:
        if method == "message/send":
            parts = (p.get("message") or {}).get("parts", [])
            text = "\n".join(x.get("text", "") for x in parts if x.get("kind", x.get("type")) == "text")
            meta = (p.get("metadata") or {})
            try:  # v2: A2A goes through the same dispatch permission + approval gate (E2)
                t, _ = create_task(c, {"title": text[:60], "kind": meta.get("kind", "generic"),
                                       "payload": {"instructions": text}, "required_caps": meta.get("required_caps", []),
                                       "requires_approval": meta.get("requires_approval"),
                                       "idempotency_key": (p.get("message") or {}).get("messageId")}, agent)
            except Forbidden as e:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32003, "message": str(e)}}
            res = {"kind": "task", "id": t["id"], "status": {"state": a2a_state(t["status"])}}
        elif method == "tasks/get":
            r = c.execute("SELECT * FROM tasks WHERE id=?", (p.get("id"),)).fetchone()
            t = row_task(r) if can_see(agent, r) else None
            if not t:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "task not found"}}
            res = {"kind": "task", "id": t["id"], "status": {"state": a2a_state(t["status"])},
                   "artifacts": ([{"parts": [{"kind": "text", "text": json.dumps(t["result"], ensure_ascii=False)}]}]
                                 if t["status"] == "done" else [])}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}
    finally:
        c.close()


DASH = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>AgentMesh</title><style>body{font:14px system-ui;margin:16px;background:#0b1020;color:#e6e9f2}
table{border-collapse:collapse;width:100%;margin-bottom:18px}td,th{border-bottom:1px solid #263050;padding:6px;text-align:left}
.on{color:#3ddc97}.off{color:#888}h2{font-size:16px}button{margin-right:4px}</style><h1>AgentMesh</h1>
<p>Admin token (kept in memory only, never stored): <input id=k type=password size=40 autocomplete=off>
<button id=go>Load</button></p><h2>Agents</h2><table id=a></table><h2>Tasks</h2><table id=t></table>
<script nonce="__NONCE__">
// v2 (E6): DOM built with textContent only; the token is never persisted, it lives in this variable only.
let K='';
function cell(tr,txt,cls){const td=document.createElement('td');td.textContent=String(txt==null?'':txt);if(cls)td.className=cls;tr.appendChild(td);return td}
function head(tbl,cols){tbl.replaceChildren();const tr=document.createElement('tr');for(const c of cols){const th=document.createElement('th');th.textContent=c;tr.appendChild(th)}tbl.appendChild(tr)}
async function api(m,p){const r=await fetch(p,{method:m,headers:{Authorization:'Bearer '+K}});return r.json()}
function btn(td,label,fn){const b=document.createElement('button');b.textContent=label;b.onclick=fn;td.appendChild(b)}
async function load(){if(!K)return;const d=await api('GET','/v1/overview');if(!d.agents)return;
const A=document.getElementById('a');head(A,['Agent','Caps','Surfaces','Last seen','']);
for(const a of d.agents){const tr=document.createElement('tr');cell(tr,(a.online?'\u25cf ':'\u25cb ')+a.name+(a.enabled?'':' (revoked)'),a.online?'on':'off');
cell(tr,a.caps.join(', '));cell(tr,a.surfaces.join(', '));cell(tr,a.last_seen_ago);const td=cell(tr,'');
if(a.enabled)btn(td,'Revoke',async()=>{await api('POST','/v1/agents/'+encodeURIComponent(a.id)+'/revoke');load()});A.appendChild(tr)}
const T=document.getElementById('t');head(T,['Task','Kind','Status','Assigned','Attempts','']);
for(const t of d.tasks){const tr=document.createElement('tr');cell(tr,t.title);cell(tr,t.kind);cell(tr,t.status);cell(tr,t.assigned_to);cell(tr,t.attempts);
const td=cell(tr,'');if(t.status==='awaiting_approval'){btn(td,'Approve',async()=>{await api('POST','/v1/tasks/'+t.id+'/approve');load()});
btn(td,'Deny',async()=>{await api('POST','/v1/tasks/'+t.id+'/deny');load()})}T.appendChild(tr)}}
document.getElementById('go').onclick=()=>{K=document.getElementById('k').value;document.getElementById('k').value='';load()};
setInterval(load,5000);
</script>"""


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    server_version = "AgentMesh/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        if os.environ.get("MESH_VERBOSE"):
            super().log_message(fmt, *a)

    # -- helpers
    def send(self, code, obj, ctype="application/json; charset=utf-8", headers=None):
        body = obj if isinstance(obj, (bytes, bytearray)) else (
            obj.encode() if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > MAX_BODY:  # v2: negative length no longer bypasses the cap (E9)
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def jbody(self):
        b = self.body()
        return json.loads(b) if b else {}

    def token(self):
        a = self.headers.get("Authorization", "")
        if a.startswith("Bearer "):
            return a[7:].strip()
        return self.headers.get("X-Mesh-Token", "")

    def who(self, tok=None, scope="bearer"):
        """scope: bearer = full API token; getonly = /g/ links only; mcp = /mcp/<tok> URL only (E5)."""
        tok = tok if tok is not None else self.token()
        if not tok:
            return None
        if scope == "bearer" and ADMIN_TOKEN and hmac.compare_digest(tok, ADMIN_TOKEN):
            return {"id": "admin", "name": "admin", "caps": json.dumps(["*", "dispatch", "approve"]), "surfaces": "[]"}
        col = {"bearer": "token_hash", "getonly": "getonly_hash", "mcp": "mcp_hash"}[scope]
        c = db()
        r = c.execute(f"SELECT * FROM agents WHERE {col}=? AND enabled=1", (h(tok),)).fetchone()
        if r:
            c.execute("UPDATE agents SET last_seen=? WHERE id=?", (now(), r["id"]))
        c.close()
        return dict(r) if r else None

    def route(self, method):
        u = urllib.parse.urlsplit(self.path)
        path, qs = u.path.rstrip("/") or "/", urllib.parse.parse_qs(u.query)
        try:
            return self._route(method, path, qs)
        except Forbidden as e:
            return self.send(403, {"error": str(e)})
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            return self.send(400, {"error": f"bad request: {e}"})
        except Exception as e:  # noqa  v2: don't leak internals to the client
            import traceback; traceback.print_exc()
            return self.send(500, {"error": "internal error", "ref": uuid.uuid4().hex[:8]})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")

    def _route(self, m, path, qs):
        # ---------- 公共
        if path == "/healthz":
            return self.send(200, {"ok": True, "version": VERSION})
        if path == "/client.py":  # 一行引导：curl -s $HUB/client.py -o mesh_client.py
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "clients", "mesh_client.py")
            with open(p, "rb") as f:
                return self.send(200, f.read(), "text/x-python; charset=utf-8")
        if path == "/dashboard":
            nonce = secrets.token_urlsafe(12)
            return self.send(200, DASH.replace("__NONCE__", nonce), "text/html; charset=utf-8", {
                "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                                           "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"})
        if path == "/.well-known/agent.json" or path == "/.well-known/agent-card.json":
            return self.send(200, agent_card())

        # ---------- 带签名的 artifact 下载（不需要 token，给只能打开链接的 agent 用）
        if m == "GET" and path.startswith("/v1/artifacts/") and "sig" in qs:
            if not check_sig(path, qs):
                return self.send(403, {"error": "bad or expired signature"})
            aid = path.rsplit("/", 1)[1]
            c = db(); r = c.execute("SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone(); c.close()
            if not r:
                return self.send(404, {"error": "not found"})
            return self.send_artifact(r)

        # ---------- GET-only 网页口：/g/<agent_token>/...
        if path.startswith("/g/"):
            return self.getonly(path, qs, m)

        # MCP 的"URL 带 token"形式：claude.ai / ChatGPT 的自定义连接器界面不能填 Header，只能填 URL
        # v2: that URL carries a separate MCP-scoped token, useless on the REST API (E5)
        url_tok = None
        if path.startswith("/mcp/"):
            url_tok, path = path.split("/", 2)[2], "/mcp"
        agent = self.who(url_tok, scope="mcp") if url_tok else self.who()
        if not agent:
            return self.send(401, {"error": "missing or bad token"})
        admin = is_admin(agent)
        caps = agent_caps(agent)
        if url_tok and path != "/mcp":
            return self.send(403, {"error": "mcp-scoped token"})

        # ---------- MCP / A2A
        if path == "/mcp":
            if m == "GET":
                return self.send(405, {"error": "SSE stream not offered; use POST"})
            msg = self.jbody()
            if isinstance(msg, list):
                out = [x for x in (handle_mcp(agent, x) for x in msg) if x]
                return self.send(200, out) if out else self.send(202, b"")
            out = handle_mcp(agent, msg)
            return self.send(200, out) if out else self.send(202, b"")
        if path == "/a2a" and m == "POST":
            return self.send(200, handle_a2a(agent, self.jbody()))

        # ---------- 管理
        if path == "/v1/agents" and m == "POST":
            if not admin:
                return self.send(403, {"error": "admin only"})
            b = self.jbody()
            aid = b.get("id") or ("ag_" + uuid.uuid4().hex[:8])
            c = db()
            c.execute("INSERT OR REPLACE INTO agents(id,name,token_hash,caps,surfaces,meta,created,last_seen,enabled) VALUES(?,?,?,?,?,?,?,NULL,1)",
                      (aid, b.get("name", aid), "pending:" + uuid.uuid4().hex, json.dumps(b.get("caps", [])),
                       json.dumps(b.get("surfaces", ["http"])), json.dumps(b.get("meta", {}), ensure_ascii=False), now()))
            out = self.issue_tokens(c, aid)
            c.close()
            return self.send(201, out)
        if path == "/v1/agents" and m == "GET":
            if not admin:
                return self.send(403, {"error": "admin only"})
            c = db()
            rows = [{"id": r["id"], "name": r["name"], "caps": json.loads(r["caps"] or "[]"), "enabled": bool(r["enabled"]),
                     "revoked": r["revoked"]} for r in c.execute("SELECT * FROM agents ORDER BY name")]
            c.close()
            return self.send(200, {"agents": rows})
        if m == "POST" and path.startswith("/v1/agents/") and path.endswith(("/revoke", "/rotate")):
            # v2 (E11): revoke disables every token of the agent and frees its leases; rotate re-issues tokens.
            if not admin:
                return self.send(403, {"error": "admin only"})
            aid, act = path.split("/")[3], path.rsplit("/", 1)[1]
            c = db()
            if not c.execute("SELECT 1 FROM agents WHERE id=?", (aid,)).fetchone():
                c.close(); return self.send(404, {"error": "no such agent"})
            if act == "revoke":
                c.execute("UPDATE agents SET enabled=0,revoked=?,token_hash=?,getonly_hash=NULL,mcp_hash=NULL WHERE id=?",
                          (now(), "revoked:" + uuid.uuid4().hex, aid))
                n = c.execute("UPDATE tasks SET status='queued',assigned_to=NULL,lease_until=NULL,updated=? "
                              "WHERE assigned_to=? AND status='leased'", (now(), aid)).rowcount
                log_event(c, None, "admin", "agent_revoked", {"agent": aid, "requeued": n})
                c.close()
                return self.send(200, {"ok": True, "revoked": aid, "requeued_tasks": n})
            out = self.issue_tokens(c, aid)
            c.execute("UPDATE agents SET enabled=1,revoked=NULL WHERE id=?", (aid,))
            log_event(c, None, "admin", "agent_rotated", {"agent": aid})
            c.close()
            return self.send(200, out)
        if path == "/v1/overview" and m == "GET":
            if not admin:
                return self.send(403, {"error": "admin only"})
            c = db(); reap(c)
            ags = [{"id": r["id"], "name": r["name"], "caps": json.loads(r["caps"] or "[]"), "enabled": bool(r["enabled"]),
                    "surfaces": json.loads(r["surfaces"] or "[]"),
                    "online": bool(r["last_seen"] and now() - r["last_seen"] < 90),
                    "last_seen_ago": (f"{int(now()-r['last_seen'])}s" if r["last_seen"] else "从未")}
                   for r in c.execute("SELECT * FROM agents ORDER BY name")]
            ts = [row_task(r) for r in c.execute("SELECT id,title,kind,status,assigned_to,attempts,updated FROM tasks ORDER BY updated DESC LIMIT 50")]
            c.close()
            return self.send(200, {"agents": ags, "tasks": ts})
        if m == "POST" and path.startswith("/v1/tasks/") and path.endswith(("/approve", "/deny")):
            # v2: approver = admin, or a dedicated identity with the `approve` capability that did NOT create the task
            # (separation of duties: a dispatcher can never approve its own work). Evidence is logged.
            tid, act = path.split("/")[3], path.rsplit("/", 1)[1]
            c = db()
            r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if not r:
                c.close(); return self.send(404, {"error": "not found"})
            if not (admin or ("approve" in caps and r["created_by"] != agent["id"])):
                c.close(); return self.send(403, {"error": "only the human owner / a separate approver can approve"})
            b = self.jbody() if int(self.headers.get("Content-Length") or 0) else {}
            new = "queued" if act == "approve" else "cancelled"
            n = c.execute(f"UPDATE tasks SET status=?,updated=?{',error=?' if new == 'cancelled' else ''} "
                          "WHERE id=? AND status='awaiting_approval'",
                          ((new, now(), "denied by approver", tid) if new == "cancelled" else (new, now(), tid))).rowcount
            if n:
                log_event(c, tid, agent["id"], "approved" if act == "approve" else "denied",
                          {"evidence": b.get("evidence") if isinstance(b, dict) else None})
            c.close()
            return self.send(200 if n else 409, {"ok": bool(n)})
        if m == "POST" and path.startswith("/v1/tasks/") and path.endswith("/cancel"):
            tid = path.split("/")[3]
            c = db()
            n = c.execute("UPDATE tasks SET status='cancelled',updated=? WHERE id=? AND status IN ('queued','awaiting_approval','leased') AND (created_by=? OR ?)",
                          (now(), tid, agent["id"], 1 if admin else 0)).rowcount
            c.close()
            return self.send(200 if n else 409, {"ok": bool(n)})

        # ---------- 任务
        if path == "/v1/tasks" and m == "POST":
            c = db()
            try:
                t, created = create_task(c, self.jbody(), agent)
            finally:
                c.close()
            return self.send(201 if created else 200, {"task": t, "created": created})
        if path == "/v1/tasks" and m == "GET":
            st = qs.get("status", [None])[0]
            c = db(); reap(c)
            where, args = [], []
            if not admin:
                where.append(VISIBLE_SQL); args += [agent["id"], agent["id"]]
            if st:
                where.append("status=?"); args.append(st)
            q = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY updated DESC LIMIT 100"
            rows = [row_task(r) for r in c.execute(q, args)]
            c.close()
            return self.send(200, {"tasks": rows})
        if m == "GET" and path.startswith("/v1/tasks/"):
            tid = path.split("/")[3]
            c = db(); r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone(); c.close()
            return self.send(200, {"task": row_task(r)}) if can_see(agent, r) else self.send(404, {"error": "not found"})
        if path == "/v1/lease" and m == "POST":
            b = self.jbody()
            t = lease_wait(agent, int(b.get("wait", 20)), clamp_lease(b.get("lease_seconds", DEFAULT_LEASE)))
            return self.send(200, {"task": t})
        if m == "POST" and path.startswith("/v1/tasks/") and path.endswith("/heartbeat"):
            b = self.jbody(); c = db()
            code, out = heartbeat(c, agent, path.split("/")[3], b.get("extend", DEFAULT_LEASE)); c.close()
            return self.send(code, out)
        if m == "POST" and path.startswith("/v1/tasks/") and path.endswith("/complete"):
            c = db(); code, out = complete_task(c, agent, path.split("/")[3], self.jbody()); c.close()
            return self.send(code, out)
        if path == "/v1/events" and m == "GET":
            since = int(qs.get("since", ["0"])[0])
            c = db()
            if admin:
                ev = [dict(r) for r in c.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 500", (since,))]
            else:  # v2: only events of tasks this agent may see
                ev = [dict(r) for r in c.execute(
                    "SELECT e.* FROM events e JOIN tasks t ON t.id=e.task_id WHERE e.seq>? AND (t.created_by=? OR t.assigned_to=?) "
                    "ORDER BY e.seq LIMIT 500", (since, agent["id"], agent["id"]))]
            c.close()
            return self.send(200, {"events": ev})

        # ---------- artifacts
        if path == "/v1/artifacts" and m in ("PUT", "POST"):
            data = self.body()
            return self.send(201, save_artifact(data, self.headers.get("Content-Type", "application/octet-stream"),
                                                qs.get("name", ["blob"])[0], agent["id"]))
        if m == "GET" and path.startswith("/v1/artifacts/"):
            aid = path.rsplit("/", 1)[1]
            c = db(); r = c.execute("SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone(); c.close()
            if not r or not (is_admin(agent) or r["owner"] == agent["id"]):  # v2: owner-only without signature (E1)
                return self.send(404, {"error": "not found"})
            return self.send_artifact(r)
        return self.send(404, {"error": "no route"})

    def issue_tokens(self, c, aid):
        tok = "mesh_" + secrets.token_urlsafe(24)
        gtok = "g_" + secrets.token_urlsafe(18)
        mtok = "mcp_" + secrets.token_urlsafe(18)
        c.execute("UPDATE agents SET token_hash=?,getonly_hash=?,mcp_hash=? WHERE id=?", (h(tok), h(gtok), h(mtok), aid))
        base = PUBLIC_URL or f"http://{self.headers.get('Host')}"
        return {"id": aid, "token": tok, "getonly_token": gtok, "mcp_token": mtok,
                "getonly_inbox": f"{base}/g/{gtok}/next", "mcp_url": f"{base}/mcp", "mcp_url_no_header": f"{base}/mcp/{mtok}",
                "note": "tokens are shown once. getonly/mcp tokens are scoped and cannot call the REST API."}

    def send_artifact(self, r):
        """v2 (E6): never render agent-uploaded content as active HTML on the hub origin."""
        mime = (r["mime"] or "application/octet-stream").split(";")[0].strip().lower()
        if mime not in SAFE_INLINE_MIME:
            mime = "application/octet-stream"
        if mime.startswith("text/") or mime == "application/json":
            mime += "; charset=utf-8"
        safe_name = "".join(ch for ch in (r["name"] or "blob") if ch.isalnum() or ch in "._-")[:80] or "blob"
        with open(os.path.join(ART_DIR, r["id"]), "rb") as f:
            data = f.read()
        return self.send(200, data, mime, {"Content-Disposition": f'attachment; filename="{safe_name}"',
                                           "Content-Security-Policy": "sandbox; default-src 'none'"})

    # GET-only：给只能"打开网页"的 agent。响应是纯文本，agent 读得懂。
    # v2 (E5): the link carries a getonly-scoped token (not the API token); every "done" link is HMAC-bound to
    # (task, attempt, agent) so it dies when the lease moves on; long results can be POSTed (E15).
    def done_sig(self, tid, attempt, aid):
        return hmac.new(SIGN_KEY.encode(), f"done|{tid}|{attempt}|{aid}".encode(), hashlib.sha256).hexdigest()[:24]

    def getonly(self, path, qs, method="GET"):
        parts = path.split("/")  # ['', 'g', token, action, (task_id)]
        if len(parts) < 4:
            return self.send(404, "usage: /g/<token>/next | /g/<token>/done/<task_id>?k=<sig>&r=<result>", "text/plain; charset=utf-8")
        agent = self.who(parts[2], scope="getonly")
        if not agent:
            return self.send(401, "bad token", "text/plain; charset=utf-8")
        act = parts[3]
        base = PUBLIC_URL or f"http://{self.headers.get('Host')}"
        if act == "next":
            t = lease_wait(agent, int(qs.get("wait", ["0"])[0]), clamp_lease(DEFAULT_LEASE * 5))
            if not t:
                return self.send(200, "NO_TASK\n暂时没有任务。过一会儿再打开这个链接。", "text/plain; charset=utf-8")
            k = self.done_sig(t["id"], t["attempts"], agent["id"])
            instr = t["payload"].get("instructions") if isinstance(t["payload"], dict) else t["payload"]
            txt = (f"TASK {t['id']}\n标题: {t['title']}\n类型: {t['kind']}\n\n指令:\n{instr}\n\n"
                   f"完成后，打开下面这个链接回报（把 结果 替换成你的结果，URL 编码；长结果可以 POST 正文到同一地址）：\n"
                   f"{base}/g/{parts[2]}/done/{t['id']}?k={k}&r=结果\n"
                   f"失败则打开：{base}/g/{parts[2]}/done/{t['id']}?k={k}&status=error&r=原因\n")
            return self.send(200, txt, "text/plain; charset=utf-8")
        if act == "done" and len(parts) >= 5:
            c = db()
            try:
                r = c.execute("SELECT * FROM tasks WHERE id=?", (parts[4],)).fetchone()
                if not r or r["assigned_to"] != agent["id"] or not hmac.compare_digest(
                        self.done_sig(r["id"], r["attempts"], agent["id"]), qs.get("k", [""])[0]):
                    return self.send(403, "ERR link not valid for this lease", "text/plain; charset=utf-8")
                st = qs.get("status", ["done"])[0]
                res = qs.get("r", [""])[0]
                if method == "POST":
                    res = self.body().decode("utf-8", "replace")
                code, out = complete_task(c, agent, parts[4], {"status": "done" if st == "done" else "error",
                                                               "result": res, "error": res if st != "done" else None})
            finally:
                c.close()
            return self.send(code, ("OK 已记录" if code == 200 else f"ERR {out}"), "text/plain; charset=utf-8")
        return self.send(404, "未知动作", "text/plain; charset=utf-8")


def main():
    global DB_PATH, ART_DIR, ADMIN_TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--db", default="mesh.db")
    ap.add_argument("--artifacts", default="artifacts")
    a = ap.parse_args()
    DB_PATH, ART_DIR = a.db, a.artifacts
    if not ADMIN_TOKEN:
        ADMIN_TOKEN = secrets.token_urlsafe(24)
        print(f"[agentmesh] 未设置 MESH_ADMIN_TOKEN，本次临时管理员 token: {ADMIN_TOKEN}")
    init_db()
    srv = ThreadingHTTPServer((a.host, a.port), H)
    srv.daemon_threads = True
    print(f"[agentmesh] hub v{VERSION} listening on {a.host}:{a.port}  db={DB_PATH}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
