# AgentMesh —— 让任何云端 Agent 都能被一个总控调度

不建网，建总线：豆包小豆、Cue、Today、Hark、ChatGPT、Claude、Manus、本地电脑、Colab GPU……
全部"向外连"一个你自己掌控的 Hub，按能力领任务、交结果。零依赖，Python 3.9+ 标准库即可。

## 5 分钟跑起来

```bash
# 1. 本机自测（会起一个临时 Hub，跑 18 个场景）
python3 tests/selftest.py

# 2. 起 Hub
export MESH_ADMIN_TOKEN=$(python3 -c "import secrets;print(secrets.token_urlsafe(32))")
python3 hub/hub.py --port 8787
# 浏览器打开 http://localhost:8787/dashboard ，填管理员 token 看节点和任务

# 3. 注册一个 agent，拿 token
curl -s -X POST localhost:8787/v1/agents -H "Authorization: Bearer $MESH_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' -d '{"id":"my-pc","caps":["shell","code"]}'

# 4. 在任意机器/沙盒里当执行者
curl -s http://<hub>/client.py -o mesh_client.py
MESH_HUB=http://<hub> MESH_TOKEN=<token> python3 mesh_client.py worker --allow git,python3

# 5. 派个任务
curl -s -X POST localhost:8787/v1/tasks -H "Authorization: Bearer $MESH_ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"title":"看看 python 版本","kind":"shell","required_caps":["shell"],"payload":{"cmd":["python3","--version"]}}'
```

上公网：`deploy/` 里有 systemd、Caddy（自动 HTTPS）、Dockerfile。

## 目录

| 路径 | 内容 |
|---|---|
| `docs/DESIGN.md` | 设计方案：对视频构思的评价打分、架构、协议、安全、路线、自评 |
| `docs/ADAPTERS.md` | 各家 agent 接入矩阵和步骤 |
| `prompts/` | 能力探针、执行者、只能浏览、总控 4 段可直接粘贴的提示词 |
| `hub/hub.py` | Hub（HTTP API + MCP + A2A + GET-only + 附件 + 审批 + 看板） |
| `clients/mesh_client.py` | 单文件客户端 / 执行器 |
| `adapters/email_gateway.py` | 邮件网关 |
| `tests/selftest.py` | 端到端自测，结果在 `tests/selftest_report.txt` |

## API 速查

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /v1/agents | 注册 agent（管理员） |
| POST | /v1/tasks | 派任务（需 dispatch 能力） |
| POST | /v1/lease | 长轮询领任务 `{"wait":20,"lease_seconds":120}` |
| POST | /v1/tasks/{id}/heartbeat | 续租 |
| POST | /v1/tasks/{id}/complete | 交结果（幂等） |
| POST | /v1/tasks/{id}/approve | 审批（仅管理员） |
| POST | /v1/tasks/{id}/cancel | 取消 |
| GET | /v1/tasks[/{id}] | 查询 |
| GET | /v1/events?since=N | 事件流 |
| PUT | /v1/artifacts?name= | 上传附件，返回签名链接 |
| POST | /mcp 或 /mcp/{token} | MCP（JSON-RPC） |
| POST | /a2a | A2A：message/send、tasks/get |
| GET | /g/{token}/next · /g/{token}/done/{id}?r= | 只能打开网页的 agent 用 |
| GET | /dashboard · /healthz · /client.py · /.well-known/agent.json | |
