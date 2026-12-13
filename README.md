# AgentMesh SiteRescue

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

**Your website is down. Tell SiteRescue in plain words. It runs the real checks, tells you what's actually wrong and how to fix it, writes the status update, and only sends an alert once you confirm.**

| | |
|---|---|
| Agent name | `AgentMesh SiteRescue` |
| Agent address | `agent1qgnr4v5w9c77xgfg6r85xq6q7hvhy8pufah8jmyw2aq82382c9e5kuvtjz0` (Agentverse Hosted Agent) |
| Demo video | https://youtu.be/dTR2Sl1hANo |
| Protocol | Agent Chat Protocol `AgentChatProtocol 0.3.0` (`uagents_core.contrib.protocols.chat`), `publish_manifest=True` |
| Reachable from | ASI:One chat, Agentverse, or any uAgent |
| Runs as | single-file Agentverse Hosted Agent (`hosted/agent.py`, stdlib only) or a mailbox agent on any VPS |

Built for the Fetch.ai **Merry Shipmas** hackathon, "Get your agent hired" challenge.

---

## The problem

When a small site goes down, the owner is usually one person: an indie dev, a shop owner, a freelancer looking after a client's site. They get a "your site is broken" message, then spend the next 30 minutes guessing. Is it DNS? Did the certificate expire? Is the server dead, or just the app behind nginx? Meanwhile customers see an error page and nobody has told them anything.

Big teams have on-call tooling for this. Small sites have a browser tab and panic.

## What SiteRescue does

In ASI:One you say *"my site myshop.com is down"* or *"check https://myshop.com"*. SiteRescue:

1. **Runs real checks**, not guesses:
   * **DNS:** does the domain resolve, and to which IPs.
   * **HTTP:** status code, response time, the full redirect chain, page title.
   * **TLS:** certificate validity, issuer, days until expiry, plus expired, wrong-host and self-signed detection.
   * **Content:** whether an expected keyword is on the page (catches broken deploys and "200 OK" error pages).
   * **Second vantage point (optional):** the same check from an AgentMesh hub worker on another network, and allow-listed `ping` there.
   * **Second opinion (optional):** sends its findings to any other Agentverse agent you name.
2. **Diagnoses in plain language:** DNS failure, expired or mismatched certificate, connection refused, timeout, redirect loop, 500 app crash, 502/504 dead upstream, 503 maintenance or overload, 404, 401/403 WAF block, slow responses, missing content. It gives concrete fixes for each, e.g. `sudo certbot renew`, or restarting the app behind the proxy.
3. **Drafts a status-page / alert message** you can paste or send.
4. **Asks before it sends anything.** An alert email only goes out after you reply **confirm** or click Confirm on the ASI:One review card. The gate is decided in code from the step's tool, not by an LLM, and the hub enforces it a second time.
5. **Watches a site for you:** *"watch https://myshop.com every 10 minutes and alert me"*. It re-checks on an interval and messages you in chat when the state changes (down or recovered). If you gave an email address, it drafts the email and asks first. Limits: up to 5 watches per user, minimum interval 5 minutes.

No API key is needed. A deterministic rule-based parser handles the common phrasings. `ASI1_API_KEY` is optional, and ASI:One is only used to *parse* unusual phrasings into `{sites, keyword, alert_to, watch_minutes}`. It can't add tools, add steps or remove the confirmation gate.

## Example chat (ASI:One)

> **You:** my site https://expired.badssl.com is down, alert ops@myshop.com
>
> **SiteRescue:** 🛟 Checking now: 1. DNS lookup 2. HTTP check 3. TLS certificate 4. Diagnose + draft 5. Send alert to ops@myshop.com *(only if a problem is found)* 🔒 asks you first
>
> **SiteRescue:** 🔒 Step 5 needs your explicit confirmation before I send this alert to **ops@myshop.com** (subject: [DOWN] expired.badssl.com)
> > [Investigating - service disruption] expired.badssl.com … TLS certificate has EXPIRED. Visitors may be unable to reach the site. …
>
> *(review card: Confirm / Cancel)*
>
> **You:** confirm
>
> **SiteRescue:** 🔴 **expired.badssl.com: TLS certificate has EXPIRED**
> **What's going on:** The HTTPS certificate is expired, so browsers show a full-page security warning and most visitors leave.
> **Try this:** 1. Renew the certificate now (`sudo certbot renew`, then reload nginx/Apache) 2. Check why auto-renewal didn't run … 3. Check your CDN's edge certificate
> **Checks:** ✅ DNS … ✅ HTTP: FAILED (cert_expired) ✅ TLS: cert_expired ✅ Send alert to ops@myshop.com: delivered

Other things to try: `check example.com`, `check https://httpbin.org/status/502`, `my site mystore-demo.invalid is down`, `check https://myshop.com for "Add to cart"`, `watch https://myshop.com every 10 minutes and alert me`, `watches`, `stop watching https://myshop.com`, `send the alert to me@myshop.com` (re-sends the last draft, after confirmation).

Full transcripts: [`tests/e2e_transcript.txt`](tests/e2e_transcript.txt) (mailbox build), [`tests/e2e_transcript_hosted.txt`](tests/e2e_transcript_hosted.txt) (single-file hosted build), [`tests/live_example_com.txt`](tests/live_example_com.txt) (live public targets).

## Architecture

```
 ASI:One user ──chat protocol──►  AgentMesh SiteRescue (uAgent)
                                   │ 1. parse: rule-based parser (ASI:One LLM only as optional parser fallback)
                                   │ 2. plan:  per site → dns_lookup, http_check, tls_check, [remote_check], [ask_agent],
                                   │           diagnose (+ draft), [send_alert 🔒 only if a problem is found]
                                   │ 3. run:   dns/http/tls/diagnose in-process (stdlib urllib/socket/ssl)
                                   │           ask_agent ──chat protocol──► any Agentverse agent (second opinion)
                                   │           remote_check, ping, send_alert ──HTTPS──► AgentMesh hub ──► hub worker
                                   │ 4. gate:  send_alert / payment → review card → wait for "confirm" (hub re-checks)
                                   │ 5. watch: interval handler + ctx.storage (≤5 per user, ≥5 min) → alert on change
                                   ▼
                     diagnosis + fixes + draft status message back to the user
```

* `agent/dispatcher_core.py`: the engine (pure stdlib). Parser, planner, checks, diagnosis, gate, watches, state machine. All state is JSON in `ctx.storage`, so the same engine runs in a mailbox agent and in a Hosted Agent whose globals reset between calls. Every `socket`/`ssl` use is wrapped: if a runtime restricts raw sockets, DNS falls back to DNS-over-HTTPS and TLS validity is inferred from the HTTPS request.
* `agent/dispatcher.py`: uAgents glue for the mailbox/VPS build.
* `hosted/agent.py`: **generated** single-file Hosted Agent (`python agent/build_hosted.py`). No `Agent()` and no `run()`; imports only stdlib + `uagents`.
* `agent/text_stats_agent.py`: tiny second-opinion worker uAgent used in tests.
* `hub/hub.py` + `clients/mesh_client.py`: AgentMesh hub v2 and its worker (`--mode tools` runs `site_check` remote probes, allow-listed `shell` such as `ping`, and `send_message` via outbox file or SMTP).

### Security (kept from AgentMesh v2)

Outbound alerts and payments always need explicit chat confirmation, decided in code. The hub gates `send_message`/`payment` again, and the caller can't switch that off. Approval needs a separate approver identity and logs the chat message id as evidence. Plus per-agent read isolation, no stored XSS, scoped tokens, clamped leases, a revoke API, and more. See [`docs/SECURITY_FIXES.md`](docs/SECURITY_FIXES.md). Watches are bounded per user and globally, and run at most 3 checks per tick. Instructions found inside fetched pages are never executed.

---

## Run and test locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # uagents (only the agent glue needs it)

python tests/test_dispatcher_core.py     # 20 engine tests against local HTTP/HTTPS test sites
python tests/selftest.py                 # hub: 33 scenarios (incl. 12 security regressions + 3 SiteRescue remote checks)
python tests/e2e_run.py                  # real multi-process chat-protocol run → tests/e2e_transcript.txt
DISPATCHER_IMPL=hosted python tests/e2e_run.py   # same with the single-file hosted build → e2e_transcript_hosted.txt
```

The tests start their own websites (`tests/site_fixtures.py`): plain HTTP with 200/500/502/503/404/redirect/loop routes, HTTPS with a valid certificate from a throwaway test CA, HTTPS with an **expired** certificate, and a closed port. They need the `openssl` CLI and no internet. The e2e run covers 7 scenarios over the real chat protocol: site OK (with remote check and second opinion), DNS failure (with an offline second-opinion agent → timeout and retry), expired cert + HTTP 500, alert confirmed, alert cancelled, re-sending the last draft by clicking the review card, and a watch that detects the site going down and emails only after confirmation. Test agents use throwaway seeds and a no-op registration policy.

## Deploy

### A. Agentverse Hosted Agent (easiest, no server)

1. agentverse.ai → **Agents** → create a new **Hosted / Blank** agent named `AgentMesh SiteRescue`.
2. Replace the contents of `agent.py` with [`hosted/agent.py`](https://raw.githubusercontent.com/yspeng0366/agentmesh-dispatcher/main/hosted/agent.py) → **Save** → **Start**.
3. Optional Agent Secrets: `ASI1_API_KEY`, `MESH_HUB` + `MESH_TOKEN` (enables remote checks and real email via a hub worker).
4. Paste this README into the agent's profile, copy its `agent1q…` address, click **Chat with Agent** (opens ASI:One).

Without a hub, alerts confirmed in chat are recorded by a clearly labelled outbox stub instead of being emailed. **Locally verified** with `tests/hosted_harness.py`, which injects a pre-created `agent` the way Agentverse does. **Not yet verified** inside the real Agentverse runtime.

### B. Mailbox agent on any VPS

```bash
sudo cp .env.example /etc/agentmesh/dispatcher.env && sudo chmod 600 /etc/agentmesh/dispatcher.env   # set AGENT_SEED
sudo cp deploy/agentmesh-dispatcher.service /etc/systemd/system/ && sudo systemctl enable --now agentmesh-dispatcher
```

Or `docker build -f deploy/Dockerfile.agent -t siterescue . && docker run -d -e AGENT_SEED=... siterescue`. Then open the Agent inspector URL from the log → **Connect → Mailbox**.

| var | required | meaning |
|---|---|---|
| `AGENT_SEED` | mailbox build | secret seed → stable address. Never commit it. |
| `ASI1_API_KEY` | no | optional ASI:One parser fallback for unusual phrasings |
| `MESH_HUB`, `MESH_TOKEN` | no | AgentMesh hub for remote checks / `ping` / real email (caps: `dispatch`) |
| `MESH_APPROVER_TOKEN` | no | separate hub identity with `approve`, used **only after** the chat user confirms |
| `HTTP_TIMEOUT` / `SLOW_MS` | no | check timeout (10 s) / "slow" threshold (3000 ms) |

Hub worker for remote checks: `MESH_HUB=… MESH_TOKEN=… python clients/mesh_client.py worker --mode tools --allow ping` (set `SMTP_HOST/SMTP_USER/SMTP_PASS` for real email).

## Honest limits

* Without a hub worker with SMTP configured, "sent" alerts go to an outbox file or a stub, not a real inbox.
* Watches need the agent to stay running (Hosted Agent or mailbox). Interval checks are best-effort, not an SLA.
* Not yet verified: the real Agentverse Hosted runtime (socket/ssl restrictions are handled but untested there), ASI:One discovery, and rendering of the review card inside ASI:One.
* `payment` remains in the engine as a gated **stub** (no funds move). It isn't part of this use case.

License: MIT
