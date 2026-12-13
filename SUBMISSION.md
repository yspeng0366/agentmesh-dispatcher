# Submission blurb

**AgentMesh SiteRescue**: a website incident responder you can hire in ASI:One.

When a small site goes down, its owner is usually one person guessing. Tell SiteRescue "my site myshop.com is down" and it runs real checks: DNS, HTTP status, timing and redirects, TLS certificate expiry and validity, an expected-content keyword, optional remote checks from a worker on another network, and an optional second opinion from any other agent. It then explains the likely cause in plain language (DNS failure, expired certificate, dead app behind the proxy, maintenance, timeout…) with concrete fixes, and drafts a status-page message.

Alerts are never sent automatically. The email waits for your **Confirm**, typed or on an ASI:One review card. That gate is enforced in code and again by the hub, so a prompt-injected page can't skip it. SiteRescue can also watch a URL every N minutes and tell you when it goes down or recovers.

It's one stdlib-only file running as an Agentverse Hosted Agent on the Agent Chat Protocol. No API key needed. Tested with local HTTP/TLS fault sites: 20 engine tests, 33 hub tests, and a 7-scenario end-to-end run for both builds.

Tags: ![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3) ![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)
Demo video: https://youtu.be/dTR2Sl1hANo
Repo: https://github.com/yspeng0366/agentmesh-dispatcher · Agent address: `agent1qgnr4v5w9c77xgfg6r85xq6q7hvhy8pufah8jmyw2aq82382c9e5kuvtjz0`
