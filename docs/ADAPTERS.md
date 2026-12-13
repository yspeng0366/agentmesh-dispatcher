# 各家 Agent 接入指南

> 原则：先用 `prompts/00_probe.md` 让 agent 自测能力，再按结果选接入面。下表是**基于各家公开资料的预判**，以探针实测为准。
> `$HUB` = 你的 Hub 地址（如 https://mesh.example.com），`$TOKEN` = 给该 agent 注册时拿到的 token。

## 先注册 agent（管理员执行一次）

```bash
curl -s -X POST $HUB/v1/agents -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"id":"xiaodou","caps":["browse","cloud_vm","douyin"],"surfaces":["http"]}'
# 返回 token / getonly_inbox / mcp_url / mcp_url_no_header —— token 只显示这一次
```

## 接入矩阵

| Agent | 推荐接入面 | 备选 | 建议能力标签 | 备注 |
|---|---|---|---|---|
| 豆包（小豆 / 云电脑） | L1 HTTP | L3 GET | browse, cloud_vm, douyin | 在云电脑终端里 `curl $HUB/client.py` 即可，不用装 Tailscale |
| Meta Muse | L1 / L2（看探针） | L3 | dispatch, plan | 适合当总控 |
| Cue（Manus） | L5 邮件 | L1（agent 自带电脑） | email, phone, browse | 每个 Cue agent 有独立邮箱，最稳是邮件网关 |
| Today（today.ai） | L1（常驻云电脑） | L5（邮箱连接器） | browse, cloud_vm, files | 定时任务里循环 `next` |
| Hark | L1（沙盒 shell 可出站） | L3（网页抓取） | browse, shell, dispatch | 可用 Hark 的定时任务定期领活 |
| ChatGPT | L2 MCP（开发者模式连接器，填 `mcp_url_no_header`） | L3 | write, plan, dispatch | 沙盒拦 tailscale，但 MCP 是官方通道 |
| ChatGPT Agent / Codex 云 | L1 | L2 | code, shell, browse | 若沙盒限制出站域名，退回 L2 |
| Claude（claude.ai） | L2 MCP（自定义连接器，填 `mcp_url_no_header`） | — | write, plan, dispatch | 推荐当总控 |
| Claude Code / Cursor / Cline / Kiro | L2 MCP 或 L1 | — | code, shell | 本地 IDE agent |
| Manus | L1 | L5 | browse, cloud_vm, code | |
| Kimi / MiniMax / 智谱 / 扣子空间 / Genspark 等 | 跑探针决定 | L3 | 按探针结果 | |
| 本地电脑（原视频的"本地 Codex"） | L1 worker（shell 模式 + 白名单） | — | shell, code, local_files | 出站领任务，不开 SSH 入站 |
| Colab / 魔搭 GPU | L1 worker（notebook 单元里跑） | — | gpu, shell | 会话断了任务自动重派 |
| AWS / VPS | L1 worker（systemd 常驻） | — | shell, server | |
| 任何讲 A2A 的 agent | L4 `$HUB/a2a` | — | — | agent card 在 `/.well-known/agent.json` |

## L1：有沙盒的 agent（把这段话发给它）

见 `prompts/10_l1_worker.md`。核心三条命令：
```bash
curl -s $HUB/client.py -o mesh_client.py
export MESH_HUB=$HUB MESH_TOKEN=$TOKEN
python3 mesh_client.py next                       # 领任务
python3 mesh_client.py done <任务ID> "结果" --file 截图.png
```

## L1：无人值守执行器（本地电脑 / VPS / GPU）

```bash
MESH_HUB=$HUB MESH_TOKEN=$TOKEN python3 mesh_client.py worker --mode shell --allow git,python3,nvidia-smi
```
Colab 单元：
```python
!curl -s $HUB/client.py -o mesh_client.py
!MESH_HUB=... MESH_TOKEN=... python3 mesh_client.py worker --mode shell --allow python3,nvidia-smi
```

## L2：MCP 连接器

- Claude：设置 → 连接器 → 添加自定义连接器 → URL 填 `mcp_url_no_header`（`$HUB/mcp/<token>`）。
- ChatGPT：设置 → 连接器（开发者模式）→ 新建 → URL 同上，认证选"无"。
- Cursor / Cline 等可以填 Header 的：URL 填 `$HUB/mcp`，Header `Authorization: Bearer $TOKEN`。
- 工具：`mesh_next_task` `mesh_complete_task` `mesh_dispatch` `mesh_status` `mesh_upload_text`。
- 注意：URL 里带 token 等于把钥匙写在网址里，只给这一个连接器用，泄露就到看板吊销重发。

## L3：只能打开网页的 agent

把注册返回的 `getonly_inbox`（`$HUB/g/<token>/next`）发给它，见 `prompts/20_l3_getonly.md`。它打开链接看到任务，做完打开回报链接即可。

## L5：邮件

跑 `adapters/email_gateway.py`（准备一个专用收件箱，设 `MESH_MAIL_ALLOW` 白名单）。主题以 `[mesh]` 开头的邮件变成任务，完成后自动回信给发件人。Cue 的 agent 用自己的邮箱发信即可派活/收结果。
