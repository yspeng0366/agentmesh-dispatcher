"""
AgentMesh Dispatcher - core engine (pure Python stdlib, no uAgents import).

The uAgents glue (dispatcher.py) and the single-file Agentverse Hosted build (build_hosted.py ->
hosted/agent.py) both drive this engine. All state lives in a key/value store (ctx.storage on uAgents)
as JSON, so the engine works the same in a long-running mailbox agent and in a Hosted Agent whose
globals are reset between calls.

Flow:  user text -> plan (ASI:One LLM or rule-based fallback) -> steps executed in order
       -> each step runs locally, on an AgentMesh hub worker, or on another uAgent (chat protocol)
       -> steps tagged payment / outbound stop and ask the user for explicit confirmation in chat
       -> combined result returned to the user.

Engine entry points return an *outbox*: a list of messages the glue must send.
    {"to": addr, "kind": "user", "text": str, "card": dict|None, "end": bool}
    {"to": addr, "kind": "agent", "text": str}
"""
import ast
import json
import math
import operator
import os
import re
import time
import urllib.error
import urllib.request
import uuid

VERSION = "1.0.0"
AGENT_NAME = "AgentMesh Dispatcher"

TOOLS = {
    "http_get": "Fetch a web page (url) and return status, title and text. Runs on an AgentMesh hub worker if a hub is configured, else locally.",
    "shell": "Run an allow-listed command on an AgentMesh hub worker (args.cmd). Never runs inside the dispatcher.",
    "calc": "Evaluate an arithmetic expression safely (args.expr).",
    "summarize": "Summarize the results of the previous steps (args.focus optional).",
    "ask_agent": "Send a chat-protocol message to another uAgent / Agentverse agent (args.address, args.text) and wait for its reply.",
    "send_message": "OUTBOUND: send a message/email (args.to, args.subject, args.body). Always needs user confirmation.",
    "payment": "PAYMENT: pay someone (args.amount, args.currency, args.payee). Always needs user confirmation.",
}
GATED_TOOLS = {"payment": "payment", "send_message": "outbound"}
PAY_WORDS = re.compile(r"\b(pay|paying|payment|purchase|buy|tip|donate|checkout|refund|wire)\b", re.I)
MONEY = re.compile(r"(?:(?P<cur1>\$|usd|usdc|fet|eur|€)\s*(?P<amt1>\d+(?:\.\d+)?))|(?:(?P<amt2>\d+(?:\.\d+)?)\s*(?P<cur2>usd|usdc|fet|eur|dollars?|euros?|\$))", re.I)
OUT_WORDS = re.compile(r"\b(email|e-mail|mail|send|notify|message|post|tweet|publish|slack|text|dm)\b", re.I)
SHELL_OUT = re.compile(r"\b(curl|wget|sendmail|mail|ssh|scp|rsync|nc)\b")
URL = re.compile(r"https?://[^\s'\"<>)]+")
ADDR = re.compile(r"\bagent1q[0-9a-z]{40,}\b")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
SPLIT = re.compile(r"(?:\n+|;\s*|,?\s+and then\s+|,?\s+then\s+|,?\s+after that,?\s+|\.\s+then\s+|\.\s+(?=[A-Z]))", re.I)
YES = re.compile(r"\b(confirm(ed)?|approve[d]?|yes|yep|ok(ay)?|go ahead|proceed|do it)\b", re.I)
NO = re.compile(r"\b(cancel(led)?|reject(ed)?|deny|denied|no|stop|abort|don'?t)\b", re.I)


def cfg(name, default=""):
    return os.environ.get(name, default)


def now():
    return time.time()


# ----------------------------------------------------------------------------- HTTP helpers
def http_json(method, url, body=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", "User-Agent": f"agentmesh-dispatcher/{VERSION}"}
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


def rule_plan(text):
    """Deterministic fallback planner: split into clauses, map each to a tool by keywords."""
    steps = []
    clauses = [c.strip(" .,") for c in SPLIT.split(text.strip()) if c and c.strip(" .,")]
    for c in clauses:
        low = c.lower()
        urls, addrs = URL.findall(c), ADDR.findall(c)
        amt, cur = _money(c)
        if addrs:
            body = ADDR.sub("", c)
            body = re.sub(r"^\s*(ask|tell|have|get|use)\s+(agent\s*)?", "", body, flags=re.I).strip(" :,.")
            body = re.sub(r"^to\s+", "", body, flags=re.I) or c
            if steps:  # give the hired agent the previous step's output as context
                body += "\n\nContext:\n{all}"
            steps.append({"title": c, "tool": "ask_agent", "args": {"address": addrs[0], "text": body}})
        elif PAY_WORDS.search(c) or (re.search(r"\b(send|transfer)\b", low) and amt is not None):
            payee = re.search(r"\bto\s+([\w@.\-]+)", c)
            steps.append({"title": c, "tool": "payment",
                          "args": {"amount": amt, "currency": cur or "USD", "payee": payee.group(1) if payee else "unknown",
                                   "memo": c}})
        elif OUT_WORDS.search(c) and not urls:
            to = EMAIL.search(c) or re.search(r"\bto\s+(@?[\w.\-]+)", c)
            quoted = re.search(r"[\"“](.+?)[\"”]", c)
            steps.append({"title": c, "tool": "send_message",
                          "args": {"to": (to.group(0) if to and "@" in to.group(0) else (to.group(1) if to else "unknown")),
                                   "subject": "AgentMesh job result",
                                   "body": quoted.group(1) if quoted else
                                   ("{prev}" if re.search(r"\b(summary|result|it|that|this)\b", low) else "{all}")}})
        elif urls:
            steps.append({"title": c, "tool": "http_get", "args": {"url": urls[0].rstrip(".,")}})
        elif "`" in c or re.match(r"^\s*(run|execute|exec|shell)\b", low):
            cmd = re.search(r"`([^`]+)`", c)
            cmd = cmd.group(1) if cmd else re.sub(r"^\s*(run|execute|exec|shell)\s*(the\s+)?(command\s*)?", "", c, flags=re.I)
            steps.append({"title": c, "tool": "shell", "args": {"cmd": cmd.strip()}})
        elif re.search(r"\b(calc|calculate|compute|evaluate|what is)\b", low) and re.search(r"\d", c):
            expr = re.sub(r"^.*?\b(calculate|calc|compute|evaluate|what is)\b", "", c, flags=re.I).strip(" ?:")
            steps.append({"title": c, "tool": "calc", "args": {"expr": expr}})
        elif re.search(r"\b(summar|tl;?dr|digest|combine|report|recap)", low):
            steps.append({"title": c, "tool": "summarize", "args": {"focus": c}})
        else:
            steps.append({"title": c, "tool": "unsupported", "args": {"reason": "no tool matched this clause"}})
    return steps


PLANNER_PROMPT = """You are the planner of "AgentMesh Dispatcher". Turn the user's job into an ordered JSON plan.
Tools (use only these):
{tools}
Reply with JSON only: {{"steps":[{{"title":"...","tool":"<tool>","args":{{...}}}}]}}
Use "{{prev}}" in args to refer to the previous step's output and "{{all}}" for all outputs so far.
Never invent URLs, addresses or amounts the user did not give. Max 8 steps."""


def llm_plan(text, key=None, base=None, model=None, timeout=25):
    key = key or cfg("ASI1_API_KEY")
    base = (base or cfg("ASI1_BASE_URL", "https://api.asi1.ai/v1")).rstrip("/")
    model = model or cfg("ASI1_MODEL", "asi1")
    prompt = PLANNER_PROMPT.format(tools="\n".join(f"- {k}: {v}" for k, v in TOOLS.items()))
    code, out = with_retries(lambda: http_json("POST", base + "/chat/completions", {
        "model": model, "temperature": 0, "max_tokens": 1200,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": text}]},
        {"Authorization": f"Bearer {key}"}, timeout=timeout), attempts=2)
    if code != 200:
        raise RuntimeError(f"ASI:One API {code}: {str(out)[:200]}")
    content = out["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        raise ValueError("planner reply had no JSON")
    steps = json.loads(m.group(0)).get("steps") or []
    clean = []
    for s in steps[:8]:
        if not isinstance(s, dict) or s.get("tool") not in TOOLS:
            continue
        clean.append({"title": str(s.get("title") or s["tool"])[:200], "tool": s["tool"],
                      "args": s.get("args") if isinstance(s.get("args"), dict) else {}})
    if not clean:
        raise ValueError("planner returned no usable steps")
    return clean


def make_plan(text):
    note = ""
    if cfg("ASI1_API_KEY"):
        try:
            steps, planner = llm_plan(text), "asi1"
        except Exception as e:  # LLM down / bad JSON -> deterministic fallback, said out loud
            steps, planner, note = rule_plan(text), "rules", f"ASI:One planner failed ({str(e)[:120]}); used rule-based fallback."
    else:
        steps, planner = rule_plan(text), "rules"
    for i, s in enumerate(steps, 1):
        s.update({"n": i, "gate": gate_for(s), "status": "pending", "result": None, "error": None,
                  "attempts": 0, "deadline": None, "hub_task": None, "approval": None})
    return {"planner": planner, "note": note, "steps": steps}


# ----------------------------------------------------------------------------- local tools
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg,
        ast.UAdd: operator.pos}
_FUNCS = {"sqrt": math.sqrt, "abs": abs, "round": round, "min": min, "max": max, "log": math.log}


def safe_calc(expr):
    expr = expr.replace("^", "**").replace("×", "*").replace("÷", "/")

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(b) > 100:
                raise ValueError("exponent too large")
            return _OPS[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
            return _FUNCS[n.func.id](*[ev(a) for a in n.args])
        raise ValueError("unsupported expression")
    return ev(ast.parse(expr.strip(), mode="eval"))


def local_fetch(url):
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"bad url {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": f"agentmesh-dispatcher/{VERSION}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw, status = r.read(2_000_000), r.status
    text = raw.decode("utf-8", "replace")
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text, flags=re.S | re.I)
    body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()
    return {"url": url, "status": status, "bytes": len(raw), "title": title.group(1).strip() if title else "",
            "text": body[:4000], "ran_on": "dispatcher"}


def result_text(res, limit=1500):
    if res is None:
        return ""
    if isinstance(res, str):
        return res[:limit]
    if isinstance(res, dict):
        if "stdout" in res:
            return (res.get("stdout") or "").strip()[:limit]
        if "title" in res and "text" in res:
            return f"{res.get('title')} (HTTP {res.get('status')}, {res.get('bytes')} bytes): {res.get('text', '')[:limit]}"
        if "summary" in res:
            return str(res["summary"])[:limit]
        if "reply" in res:
            return str(res["reply"])[:limit]
        if "receipt" in res:
            return f"receipt {res['receipt']} ({'SIMULATED' if res.get('simulated') else 'real'})"
        if "delivered_via" in res:
            return f"delivered to {res.get('to')} via {res['delivered_via']}"
    return json.dumps(res, ensure_ascii=False)[:limit]


def summarize(texts, focus=""):
    joined = "\n".join(f"- {t}" for t in texts if t)
    if cfg("ASI1_API_KEY"):
        try:
            code, out = with_retries(lambda: http_json("POST", cfg("ASI1_BASE_URL", "https://api.asi1.ai/v1").rstrip("/") + "/chat/completions", {
                "model": cfg("ASI1_MODEL", "asi1"), "max_tokens": 400, "temperature": 0.2,
                "messages": [{"role": "system", "content": "Summarize these agent outputs in <=5 short bullet points."},
                             {"role": "user", "content": f"Focus: {focus}\n{joined[:6000]}"}]},
                {"Authorization": f"Bearer {cfg('ASI1_API_KEY')}"}, timeout=25), attempts=2)
            if code == 200:
                return {"summary": out["choices"][0]["message"]["content"].strip(), "by": "asi1"}
        except Exception:
            pass
    # extractive fallback: first sentence of each output, capped
    bullets = []
    for t in texts:
        if not t:
            continue
        first = re.split(r"(?<=[.!?])\s+", t.strip())[0]
        bullets.append("• " + first[:220])
    return {"summary": "\n".join(bullets) or "(nothing to summarize)", "by": "extractive"}


def fill(value, job, n):
    """Replace {prev} / {all} placeholders with earlier step outputs."""
    if isinstance(value, dict):
        return {k: fill(v, job, n) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, job, n) for v in value]
    if not isinstance(value, str):
        return value
    done = [s for s in job["steps"][:n - 1] if s["status"] == "done"]
    prev = result_text(done[-1]["result"]) if done else ""
    allr = "\n".join(f"[{s['n']}] {s['tool']}: {result_text(s['result'], 600)}" for s in done)
    return value.replace("{prev}", prev).replace("{all}", allr)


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
        jid = self._get("user:" + user)
        job = self._job(jid) if jid else None
        sel = parse_selection(text)
        if job and job["state"] == "awaiting_confirmation":
            if sel is True:
                return self._decide(job, True, msg_id)
            if sel is False:
                return self._decide(job, False, msg_id)
            step = job["steps"][job["cursor"]]
            return [self._msg(user, f"Step {step['n']} is waiting for your decision. Reply **confirm** to run it or **cancel** to skip it.",
                              card=review_card(job, step))]
        low = text.lower()
        if low in ("help", "/help", "hi", "hello", "start", ""):
            return [self._msg(user, HELP)]
        if low in ("status", "/status"):
            return [self._msg(user, render_status(job) if job else "No job yet. Describe one in plain language.")]
        if job and job["state"] == "running" and low in ("cancel", "stop", "abort"):
            return self._finish(job, cancelled=True)
        if job and job["state"] == "running":
            return [self._msg(user, "I'm still working on your previous job; say **status** to see it or **cancel** to stop it.")]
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
        """Called on an interval: poll hub tasks, enforce timeouts, retry."""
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
                    step.update(status="done", result=t.get("result"))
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
                                                       "approval (no approver identity configured on this dispatcher)."))
            if step["deadline"] and now() > step["deadline"]:
                if step.get("hub_task"):
                    self.hub.cancel(step["hub_task"])
                if step["tool"] == "ask_agent":
                    self._drop_pending(step["args"].get("address"), job["id"], step["n"])
                out += self._retry_or_fail(job, step, f"timed out after {int(step['_timeout'])}s")
        return out

    # -- internals
    def _msg(self, to, text, card=None, end=False):
        return {"to": to, "kind": "user", "text": text, "card": card, "end": end}

    def _log(self, job, line):
        job.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {line}")
        job["log"] = job["log"][-40:]
        self._save(job)

    def _new_job(self, user, text):
        plan = make_plan(text)
        job = {"id": uuid.uuid4().hex[:10], "user": user, "request": text, "state": "running", "cursor": 0,
               "planner": plan["planner"], "steps": plan["steps"], "created": now(), "log": []}
        self.st.set("user:" + user, job["id"])
        self._set_active(self._active() + [job["id"]])
        self._log(job, f"planned {len(job['steps'])} steps with {plan['planner']}")
        out = [self._msg(user, render_plan(job, plan["note"]))]
        if all(s["tool"] == "unsupported" for s in job["steps"]):
            return out + self._finish(job)
        return out + self._advance(job)

    def _advance(self, job):
        """Run steps from the cursor until one must wait (hub/agent/approval) or the job ends."""
        out = []
        while job["cursor"] < len(job["steps"]):
            step = job["steps"][job["cursor"]]
            if step["status"] in ("done", "failed", "skipped"):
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

    def _start(self, job, step):
        step["attempts"] += 1
        args = fill(step["args"], job, step["n"])
        tool = step["tool"]
        out = []
        try:
            if tool == "calc":
                step.update(status="done", result={"expr": args.get("expr"), "value": safe_calc(str(args.get("expr", "")))})
            elif tool == "summarize":
                texts = [result_text(s["result"], 800) for s in job["steps"][:step["n"] - 1] if s["status"] == "done"]
                step.update(status="done", result=summarize(texts, args.get("focus", "")))
            elif tool == "unsupported":
                step.update(status="failed", error="I couldn't map this clause to a tool (try: fetch <url>, run `cmd`, "
                                                    "calculate, summarize, ask agent1q…, email …, pay …)")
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
            elif tool in ("http_get", "shell", "send_message", "payment"):
                if not self.hub.enabled:
                    if tool == "shell":
                        raise RuntimeError("shell steps need an AgentMesh hub worker (MESH_HUB/MESH_TOKEN not set)")
                    step.update(status="done", result=self._local_fallback(tool, args, job))
                else:
                    kind, caps = {"http_get": ("http_get", ["http"]), "shell": ("shell", ["shell"]),
                                  "send_message": ("send_message", ["outbox"]), "payment": ("payment", ["payments"])}[tool]
                    payload = dict(args)
                    if tool == "shell":
                        payload["cmd"] = args.get("cmd")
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
        if tool == "http_get":
            return local_fetch(args.get("url", ""))
        if tool == "send_message":  # no hub: record to a local outbox file (stub, clearly labelled)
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
        if step["attempts"] < self.MAX_ATTEMPTS and step["tool"] not in ("unsupported", "calc"):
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
            out = [self._msg(job["user"], f"OK, step {step['n']} ({step['tool']}) will NOT run.")]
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
HELP = (f"**{AGENT_NAME}** - describe a job in plain language and I'll plan it, hire worker agents for each step, "
        "track them, and bring back one combined result. Anything that spends money or sends a message waits for "
        "your explicit **confirm**.\n\nExample: *Fetch https://example.com then run `python3 -c \"print(6*7)\"` then "
        "summarize it then email the summary to me@example.com*\n\nCommands: **status**, **cancel**.")
ICON = {"done": "✅", "failed": "❌", "skipped": "⏭️", "pending": "•", "waiting": "⏳", "awaiting_approval": "🔒"}
WHERE = {"http_get": "hub worker / local", "shell": "hub worker", "calc": "dispatcher", "summarize": "dispatcher",
         "ask_agent": "uAgent", "send_message": "hub outbox worker", "payment": "hub payment worker (stub)",
         "unsupported": "-"}


def render_plan(job, note=""):
    lines = [f"**Plan** (job `{job['id']}`, planner: {job['planner']})"]
    for s in job["steps"]:
        g = f"  🔒 needs your confirmation ({s['gate']})" if s["gate"] else ""
        lines.append(f"{s['n']}. `{s['tool']}` → {WHERE.get(s['tool'], '?')}: {s['title'][:120]}{g}")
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
    ok = sum(1 for s in job["steps"] if s["status"] == "done")
    lines = [f"**Result** for job `{job['id']}` - {ok}/{len(job['steps'])} steps done"
             + (" (job cancelled)" if job["state"] == "cancelled" else "")]
    for s in job["steps"]:
        lines.append(f"{ICON.get(s['status'], '?')} **{s['n']}. {s['tool']}** - {s['title'][:80]}")
        if s["status"] == "done":
            r = s["result"]
            if s["tool"] == "summarize" and isinstance(r, dict):
                lines.append("   " + r.get("summary", "").replace("\n", "\n   "))
            elif s["tool"] == "calc" and isinstance(r, dict):
                lines.append(f"   = {r.get('value')}")
            elif s["tool"] == "ask_agent" and isinstance(r, dict):
                lines.append(f"   reply: {str(r.get('reply'))[:400]}")
            else:
                lines.append(f"   {result_text(r, 300)}")
        elif s.get("error"):
            lines.append(f"   {s['error']}")
    return "\n".join(lines)


def approval_text(step):
    a = step["args"]
    if step["gate"] == "payment":
        what = f"pay **{a.get('amount')} {a.get('currency')}** to **{a.get('payee')}**"
    else:
        what = f"send a message to **{a.get('to')}** (subject: {a.get('subject')})\n> " + str(a.get("body", ""))[:600].replace("\n", "\n> ")
    return (f"🔒 Step {step['n']} needs your explicit confirmation before I {what}\n\n"
            "Reply **confirm** to run it, or **cancel** to skip it.")


def review_card(job, step):
    a = step["args"]
    rows = [{"label": "Job", "value": job["id"]}, {"label": "Step", "value": f"{step['n']}. {step['tool']}"},
            {"label": "Gate", "value": step["gate"]}]
    if step["gate"] == "payment":
        rows += [{"label": "Amount", "value": f"{a.get('amount')} {a.get('currency')}"}, {"label": "Payee", "value": str(a.get("payee"))}]
    else:
        rows += [{"label": "To", "value": str(a.get("to"))}, {"label": "Message", "value": str(a.get("body", ""))[:300]}]
    return {"title": "Confirm step before it runs", "summary_rows": rows,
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
