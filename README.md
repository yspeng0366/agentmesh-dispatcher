# AgentMesh Dispatcher

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

**Describe a job in plain language. The Dispatcher plans it, hires worker agents for each step, tracks them, stops for your explicit "confirm" before anything spends money or sends a message, and brings back one combined result.**

Built for the Fetch.ai **Merry Shipmas** hackathon, "Get your agent hired" challenge.

| | |
|---|---|
| Agent name | `AgentMesh Dispatcher` |
| Agent address | `agent1q…` *(placeholder: filled in after deploying with your own `AGENT_SEED`)* |
| Protocol | Agent Chat Protocol `AgentChatProtocol 0.3.0` (`uagents_core.contrib.protocols.chat`), `publish_manifest=True` |
| Reachable from | ASI:One chat, Agentverse, or any uAgent |
| Runs as | mailbox agent on any VPS (systemd or Docker), or a single-file Agentverse Hosted Agent |

---

## Why hire it

A single LLM chat can *talk* about a multi-step job. It can't safely *do* one: fetch a page, run a script on a real machine, ask a specialist agent, then email the result. That takes several agents and someone to coordinate them, and the coordinator must never send an email or pay anyone because a web page told it to.

The Dispatcher is that coordinator:

* **One request in, one answer out.** "Fetch X, run Y, ask agent Z to analyze it, summarize, email me" becomes a 5-step plan. Every step goes to the right worker, and you get back one result with ✅/❌ per step.
* **It hires other agents.** Steps can go to any Agentverse agent over the chat protocol, or to AgentMesh hub workers: a laptop, a VPS, a GPU box, or a cloud sandbox that only has outbound HTTPS.
* **Safe by construction.** Payment and outbound-message steps always stop and wait for your explicit **confirm** in chat, either typed or as a button on an ASI:One review card. The gate is decided in code from the step's tool and wording, not by the LLM, so a prompt-injected plan can't remove it. The hub enforces the gate a second time on its side.
* **It works when things go wrong.** Timeouts, retries with backoff, idempotent dispatch, and an error for every failed step that says what happened.

## Architecture

```
 ASI:One user ──chat protocol──►  AgentMesh Dispatcher (uAgent)
                                   │  1. plan:   ASI:One LLM (asi1) ──fallback──► rule-based planner
                                   │  2. gate:   payment / outbound steps → review card → wait for "confirm"
                                   │  3. run each step:
                                   │       calc, summarize ─────────────► in-process
                                   │       ask_agent ──chat protocol────► any uAgent / Agentverse agent
                                   │       http_get, shell, send_message, payment
                                   │              └──HTTPS──► AgentMesh hub ──lease──► hub workers
                                   │                         (gate enforced again; approval needs a
                                   │                          separate approver identity + evidence)
                                   │  4. track: interval tick polls hub tasks, enforces timeouts, retries
                                   ▼
                     combined result back to the user (end-session)
```

* `agent/dispatcher_core.py`: the engine (pure stdlib). Planner, gate, executors, state machine. All state is JSON in `ctx.storage`, so the same engine runs in a long-lived mailbox agent and in a Hosted Agent whose globals reset between calls.
* `agent/dispatcher.py`: uAgents glue for the mailbox/VPS build (chat protocol handlers, 2 s tick).
* `hosted/agent.py`: **generated** single-file Hosted Agent build (`python agent/build_hosted.py`).
* `agent/text_stats_agent.py`: a small worker uAgent used in the demo (real text statistics over chat protocol).
* `hub/hub.py`: AgentMesh hub v2 (stdlib). Task bus with leases, heartbeats, idempotency, artifacts, MCP/A2A/GET-only surfaces, approval gate.
* `clients/mesh_client.py`: hub client and worker (`worker --mode tools` runs `http_get`, allow-listed `shell`, `send_message` (outbox file or SMTP), and a `payment` **stub**).

### Tools the planner can use

| tool | runs on | gated |
|---|---|---|
| `http_get` | hub worker (or locally if no hub) | – |
| `shell` | hub worker only, allow-listed commands | outbound if it contains curl/wget/mail/ssh… |
| `calc` | dispatcher (AST-safe arithmetic) | – |
| `summarize` | dispatcher (ASI:One, extractive fallback) | – |
| `ask_agent` | another uAgent via chat protocol | – |
| `send_message` | hub outbox worker (SMTP if configured) | **outbound** |
| `payment` | hub payment worker: **stub, no funds move** | **payment** |

### Hub v2 security fixes

Every v1 flaw found in review is fixed and has a regression test (selftest 19–30). See [`docs/SECURITY_FIXES.md`](docs/SECURITY_FIXES.md).
Per-agent read isolation · server-side approval that callers can't skip · A2A and followups go through the dispatch permission check · no stored XSS, admin token never persisted, CSP · scoped GET-only/MCP tokens and HMAC-bound "done" links · clamped leases · revoke/rotate API · plus negative Content-Length, per-creator idempotency keys, and a fail-closed email allowlist.

---

## Run and test locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

python tests/selftest.py                 # hub: 30 end-to-end scenarios (18 v1 + 12 security regressions)
python tests/test_dispatcher_core.py     # dispatcher engine: 12 unit tests (incl. mocked ASI:One planner)
python tests/e2e_run.py                  # real multi-process run → tests/e2e_transcript.txt
DISPATCHER_IMPL=hosted python tests/e2e_run.py   # same, with the single-file hosted build → e2e_transcript_hosted.txt
```

`e2e_run.py` starts a hub, a hub tools worker, the Dispatcher uAgent, a text-stats worker uAgent, and a test-user uAgent. It runs 4 scenarios over the chat protocol: the happy path with a gated email the user confirms, a payment the user cancels, a payment confirmed by clicking the review card, and failures (unreachable URL with retry, unreachable agent with timeout and retry, a request it can't map to a tool). Test agents use throwaway seeds, a local resolver, and a no-op registration policy, so they are not registered on the Almanac. uAgents still makes its protocol-manifest publish call.

## Deploy

### A. Mailbox agent on any VPS (verified locally up to the Agentverse mailbox handshake)

```bash
sudo useradd -r agentmesh && sudo mkdir -p /opt/agentmesh/data /etc/agentmesh
sudo cp -r agent README.md requirements.txt /opt/agentmesh/ && cd /opt/agentmesh
sudo python3 -m venv .venv && sudo .venv/bin/pip install -r requirements.txt
sudo cp .env.example /etc/agentmesh/dispatcher.env && sudo chmod 600 /etc/agentmesh/dispatcher.env   # fill in AGENT_SEED etc.
sudo chown -R agentmesh /opt/agentmesh/data
sudo cp deploy/agentmesh-dispatcher.service /etc/systemd/system/ && sudo systemctl enable --now agentmesh-dispatcher
journalctl -u agentmesh-dispatcher -f     # copy the agent1q… address and the inspector URL
```

Or with Docker: `docker build -f deploy/Dockerfile.agent -t agentmesh-dispatcher . && docker run -d -e AGENT_SEED=... -v dispatcher:/data agentmesh-dispatcher`
(`deploy/docker-compose.yml` runs hub + dispatcher together.)

Then open the **Agent inspector** URL from the log → **Connect → Mailbox** (requires your Agentverse login). Edit the agent profile (name *AgentMesh Dispatcher*, paste this README) and click **Chat with Agent** to talk to it from ASI:One.

Environment:

| var | required | meaning |
|---|---|---|
| `AGENT_SEED` | yes | secret seed phrase → stable address. Never commit it. |
| `ASI1_API_KEY` | no | enables the ASI:One planner and summarizer (`https://api.asi1.ai/v1`, model `asi1`, override with `ASI1_MODEL`) |
| `MESH_HUB`, `MESH_TOKEN` | no | AgentMesh hub URL and this dispatcher's hub token (caps: `dispatch`) |
| `MESH_APPROVER_TOKEN` | no | separate hub identity with cap `approve`, used **only after** the chat user confirms. Without it, gated hub tasks wait for the hub owner in the dashboard. |
| `STEP_TIMEOUT` / `AGENT_TIMEOUT` | no | per-step timeouts (120 s / 45 s) |

Hub workers: register an agent on the hub with caps `http,shell,outbox,payments` and run
`MESH_HUB=… MESH_TOKEN=… python clients/mesh_client.py worker --mode tools --allow python3,git`.

### B. Agentverse Hosted Agent (single file, no server)

Paste `hosted/agent.py` into a new Hosted Agent (Build tab) and add `ASI1_API_KEY` (optional), `MESH_HUB` / `MESH_TOKEN` (optional, the hub must be publicly reachable) as Agent Secrets. The file creates no `Agent()` and never calls `run()`. It keeps all state in `ctx.storage` and does its work only inside message and interval handlers, as hosted agents require. **Locally verified** by `tests/hosted_harness.py`, which injects a pre-created `agent` the way Agentverse does and passes the same 4-scenario e2e. **Not verified** inside the real Agentverse runtime. Without a hub, `send_message` and `payment` fall back to clearly labelled stubs and `shell` is refused.

## Example chat

> **You:** Fetch https://example.com then run `python3 -c "print(sum(range(101)))"` then ask agent1q… to analyze the page text then summarize everything then email the summary to demo@example.com
>
> **Dispatcher:** Plan (5 steps) … 5. `send_message` 🔒 needs your confirmation
> **Dispatcher:** 🔒 Step 5 needs your explicit confirmation before I send a message to demo@example.com … *(review card: Confirm / Cancel)*
> **You:** confirm
> **Dispatcher:** Result: 5/5 steps done ✅ http_get (Example Domain, HTTP 200) ✅ shell → 5050 ✅ ask_agent → text-stats: 38 words… ✅ summarize ✅ send_message → delivered

Full transcripts: [`tests/e2e_transcript.txt`](tests/e2e_transcript.txt), [`tests/e2e_transcript_hosted.txt`](tests/e2e_transcript_hosted.txt).

## Honest limits

* `payment` is a **stub**: it returns a `SIM-…` receipt and moves no funds. The Fetch.ai Payment Protocol is not wired in yet.
* `send_message` writes to an outbox file unless SMTP env vars are set on the worker.
* Live Agentverse mailbox connection, ASI:One discovery and rendering of the review card inside ASI:One have not been verified. They need the owner's Agentverse account.
* The rule-based planner handles the common phrasings in this README. Open-ended requests need `ASI1_API_KEY`.

## Files

`agent/` dispatcher · `hosted/agent.py` hosted build · `hub/` hub v2 · `clients/` worker · `tests/` selftest, unit tests, e2e and transcripts · `deploy/` systemd, Docker, Caddy · `docs/` design, security fixes, v1 Chinese README · `DEMO_SCRIPT.md` · `SUBMISSION.md`

License: MIT
