# Demo video script: AgentMesh SiteRescue (≈4 min)

**Setup before recording (one time):** deploy `hosted/agent.py` as an Agentverse Hosted Agent named *AgentMesh SiteRescue* (README → Deploy A), press **Start**, then click **Chat with Agent** so ASI:One opens a chat with it. Use a clean browser window at 100% zoom. Every demo target below is public and safe:

| Target | What it shows |
|---|---|
| `example.com` | a healthy site |
| `mystore-demo.invalid` | a domain that doesn't resolve (`.invalid` never resolves, by RFC) |
| `https://expired.badssl.com` | an expired TLS certificate |
| `https://httpbin.org/status/502` | a dead app behind a proxy (HTTP 502) |

If the review card doesn't render in ASI:One, typing `confirm` / `cancel` does the same thing.

---

**0:00–0:20 · Hook**
*Screen: ASI:One chat with AgentMesh SiteRescue.*
"Your website just went down. You're a team of one. Is it DNS? The certificate? The server? SiteRescue answers that in seconds, writes the status update for you, and never sends an alert without your OK."

**0:20–0:50 · Healthy site**
Type: `check example.com`
*Show the plan (DNS → HTTP → TLS → Diagnose), then the green result: HTTP 200, response time, certificate days left.*
"These are real checks: DNS resolution, HTTP status and timing, the TLS certificate. Not an LLM guessing."

**0:50–1:20 · Site down: DNS**
Type: `my site mystore-demo.invalid is down`
*Show 🔴 "does not resolve (DNS failure)", the three fixes, and the draft status message.*
"Plain-language cause, concrete fixes (check the registrar, the A record, propagation), and a status message I can paste anywhere."

**1:20–2:20 · Expired certificate → alert, confirmed**
Type: `my site https://expired.badssl.com is down, alert ops@myshop.com`
*Show the plan: step 5 "Send alert … only if a problem is found 🔒 asks you first".*
*Show the confirmation message and review card with To, Subject and the exact alert text.*
"It found the real cause: the certificate expired. Before anything leaves, it shows me exactly what it will send and to whom. That gate is enforced in code, not left to the language model, so a malicious web page can't talk it into emailing someone."
*Click **Confirm**.* Show the final report: diagnosis, `sudo certbot renew` fix, "Send alert … delivered".
"In this demo build the alert goes to a labelled outbox. Connect an AgentMesh hub worker with SMTP and it's a real email."

**2:20–2:50 · 502 → alert, cancelled**
Type: `check https://httpbin.org/status/502 and email ops@myshop.com`
*Card appears → click **Cancel** → "Nothing was sent."*
"502 means the proxy is fine but the app behind it is dead, so restart the app and check its logs. And this time I cancel, so nothing goes out."

**2:50–3:25 · Watch mode**
Type: `watch https://example.com every 10 minutes and alert me` → show "👀 Watching … First check: 🟢".
Type: `watches` → show the list (1/5).
Type: `stop watching https://example.com` → "Stopped watching".
"It can keep watching. When the state changes, down or recovered, it messages me here and drafts the alert, still asking before any email. Max 5 watches per user, minimum every 5 minutes."

**3:25–3:50 · How it's built**
*Screen: README architecture + the test transcript.*
"One stdlib-only file runs as an Agentverse Hosted Agent over the Agent Chat Protocol. Optional extras: a second opinion from any other agent, and remote checks from an AgentMesh hub worker on another network. It's tested against local test sites with real HTTP errors, an expired certificate and DNS failures: 20 engine tests, 33 hub tests, and a 7-scenario end-to-end run for both builds."

**3:50–4:00 · Close**
"AgentMesh SiteRescue. Say your site is down, find out why, and decide what gets sent."
