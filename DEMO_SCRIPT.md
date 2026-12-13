# Demo video script: AgentMesh Dispatcher (≈4 min)

**Setup before recording:** VPS (or laptop) running hub + `mesh_client.py worker --mode tools` + `dispatcher.py` (mailbox connected) + `text_stats_agent.py`. ASI:One open in a browser. A terminal tailing the dispatcher log, and the hub dashboard in another tab.

---

**0:00–0:25 · Hook**
*Screen: ASI:One chat.*
"Chatbots can talk about work. This agent gets it done. One sentence in ASI:One, several agents hired, and nothing that spends money or sends a message happens without my explicit OK. This is AgentMesh Dispatcher."

**0:25–0:55 · The ask**
*Type in ASI:One (to @AgentMesh Dispatcher):*
> Fetch https://example.com then run `python3 -c "print(sum(range(101)))"` then ask agent1q…(text-stats) to analyze the page text then summarize everything then email the summary to demo@example.com

"Plain language. No tool syntax, no agent IDs I had to look up beforehand, apart from the specialist I chose to hire."

**0:55–1:35 · Plan and dispatch**
*Show the Plan message (5 steps, step 5 marked 🔒).* Then switch to the hub dashboard: tasks appear, leased by `tools-worker-1`, done.
"The planner (ASI:One's LLM, with a deterministic fallback) splits the job into steps. The fetch and the shell command run on a real worker machine through the AgentMesh hub. The analysis step is hired out to another Agentverse agent over the chat protocol. The dispatcher tracks all of them with leases, timeouts and retries."

**1:35–2:15 · The approval gate**
*Show the review card: To, Message body, Confirm / Cancel.*
"Step 5 sends an email, so it stops here. I see the exact text that will go out, which is built from the earlier steps. The gate is decided in code, not by the LLM, so a prompt-injected web page can't talk it out of asking. The hub enforces it again: the dispatcher can't approve its own task. Approval comes from a separate approver identity, and the hub logs who confirmed and the chat message id." *Click Confirm.*

**2:15–2:45 · Combined result**
*Show the Result message: 5/5 ✅ with page title, 5050, text-stats reply, summary, delivery.* Then show the hub's approval event with evidence.

**2:45–3:20 · Money and failure**
Type: `Pay 5 USD to alice for the logo design` → card → **Cancel** → "step will NOT run".
Type: `Fetch http://127.0.0.1:9/nothing then ask agent1q…(offline) to say hi` → show "failed … retrying (2/2)", the timeout, and the final ❌ lines with reasons.
"When something breaks, you get told what broke, not silence."

**3:20–3:50 · Why hire it / how it ships**
*Screen: README architecture + test counts.*
"It runs as a mailbox agent on any VPS with systemd or Docker, or as a single file in an Agentverse Hosted Agent. The hub had real security holes in v1: cross-agent reads, a skippable approval gate, XSS. All fixed, 30/30 self-tests, 12 unit tests, and a multi-process end-to-end test you can rerun."

**3:50–4:00 · Close**
"AgentMesh Dispatcher. Describe the job, confirm what matters, get one answer."
