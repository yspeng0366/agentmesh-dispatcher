# Hub v2: security fixes and their tests

Review findings came from the v1 code review (E1–E15). Every fix below has a regression test in `tests/selftest.py`.

| # | v1 flaw | v2 fix | test |
|---|---|---|---|
| E1 | Any agent could read every task, result, event and artifact | `can_see()`: a non-admin sees only tasks it created or is/was assigned. This covers `GET /v1/tasks[/{id}]`, `/v1/events`, MCP `mesh_status` and A2A `tasks/get`. Artifacts fetched with a token are owner-only; everyone else needs the signed URL. | 19 |
| E4 | Caller could switch approval off (`requires_approval:false`, `kind:"pay"`) | `needs_approval()` is decided by the hub from the kind (exact set + prefixes: pay*, purchase, buy, transfer, send*, email, message, post, publish, delete*, wipe…). Callers can only turn it **on**. | 20 |
| E3 | Workers could create ungated tasks through `complete.followups` | Followups need the `dispatch` cap and go through the same `create_task()` choke point and gate | 21 |
| E2 | A2A `message/send` bypassed the dispatch permission | A2A goes through `create_task()` (dispatch cap + gate). Without the cap it returns JSON-RPC error −32003. | 22 |
| – | Approval separation | Only the admin, or an identity with the `approve` cap that **did not create** the task, can approve or deny. Evidence (chat user, message id) is logged in the event. | 23 |
| E6 | Stored XSS → theft of the admin token from `localStorage` | Dashboard builds the DOM with `textContent` only, and the token stays in a JS variable (never persisted). Strict nonce CSP, `X-Frame-Options: DENY`, `nosniff` on every response. Artifacts are served as `attachment` with `CSP: sandbox`; anything not on a safe inline list becomes `application/octet-stream`. | 24 |
| E5 | GET-only link and MCP URL contained the full API token | Separate scoped tokens: `getonly_token` works only on `/g/…`, `mcp_token` only on `/mcp/{tok}`, and neither works as a Bearer token. Every "done" link carries an HMAC bound to (task, attempt, agent), so it stops working once the lease moves. | 25, 26 |
| E15 | GET-only results over 64 KB failed with 414 | `POST` the result body to the same done link | 25 |
| E7 | `lease_seconds` / heartbeat `extend` unbounded (could lock a task for years) | Clamped to 1–900 s | 27 |
| E11 | No way to revoke an agent | `POST /v1/agents/{id}/revoke` kills all its tokens at once and requeues its leases. `/rotate` issues fresh tokens. Dashboard has a Revoke button. | 28 |
| E9 | `Content-Length: -1` bypassed the size cap and hung a thread | Negative or oversized length → 400 | 29 |
| E8 | Idempotency keys were global, so one tenant could read another's task | Keys are namespaced per creator | 30 |
| E12 | Email gateway accepted everyone when the allowlist was empty | Fails closed | 16 |
| – | 500 errors leaked exception text; a stale worker could complete a requeued task | Generic 500 with a reference id. Complete requires an active lease, and retry clears `assigned_to`. | 12 |

Not addressed (documented): in-memory upload buffering (E10), single-hub SPOF, no integrity pinning for `/client.py`, `--allow python3` still means arbitrary code on that worker (operator's choice).
