# Submission blurb

**AgentMesh Dispatcher** — hire one agent, get a whole team.

Describe a multi-step job in plain language in ASI:One. The Dispatcher plans it (ASI:One LLM with a deterministic fallback), hires worker agents for each step (other Agentverse agents over the Agent Chat Protocol, or machines on a self-hosted AgentMesh hub that only need outbound HTTPS), tracks them with timeouts, retries and idempotent dispatch, and returns one combined result.

Anything that pays someone or sends a message stops for your explicit **Confirm**, typed or on an ASI:One review card. The gate is enforced in code and again by the hub, which requires a separate approver identity and logs the confirmation. A prompt-injected plan can't skip it.

Real tool execution: HTTP fetches and allow-listed shell commands on worker machines, agent-to-agent calls, safe arithmetic, summarization, and outbound messages via outbox/SMTP. Payment is a labelled stub. Ships as a mailbox agent (systemd/Docker) or a single-file Agentverse Hosted Agent. Tests: 30/30 hub self-tests (including 12 security regressions for every flaw found in review), 12 engine unit tests, and a multi-process end-to-end transcript.

Tags: ![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3) ![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)
Repo: https://github.com/yspeng0366/agentmesh-dispatcher · Agent address: `agent1q…` (after deploy)
