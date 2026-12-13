# 演示视频录制脚本（中文分步版）：AgentMesh SiteRescue

> 目标：录一条约 4 分钟的演示视频，交给 Merry Shipmas。照着做就行，不需要懂代码。
> 视频里屏幕上的字和你念的话用英文（评委是英文的）。每句都附了中文意思，方便你理解。
> 你只需要准备：一个 Agentverse 账号、一个浏览器、一个录屏工具（Windows 用 Xbox Game Bar：Win+Alt+R；Mac 用 Shift+Command+5；也可以用 OBS）。

---

## 第一部分：录制前的准备（只做一次，大约 10 分钟，不用录）

**步骤 1：把 agent 部署到 Agentverse**

1. 打开 https://agentverse.ai 并登录。
2. 左侧点 **Agents**，再点 **+ New Agent**（有的界面叫 **Launch an Agent**），选 **Blank Agent / Hosted Agent**（不需要服务器的托管版）。
3. 名字填：`AgentMesh SiteRescue`
4. 进入编辑器后，会看到一个叫 `agent.py` 的文件。点进去，**全选并删除**里面原有的代码。
5. 在浏览器新标签页打开下面这个链接，按 Ctrl+A（Mac 是 Command+A）全选，再复制：
   `https://raw.githubusercontent.com/yspeng0366/agentmesh-dispatcher/main/hosted/agent.py`
6. 回到 Agentverse 编辑器，粘贴进 `agent.py`，点 **Save**，再点 **Start**（或 **Run**）。
7. 看下方的日志（Logs）窗口。没有红色报错，就说明启动成功。
8. 在 agent 的概览页（Overview）找到以 `agent1q` 开头的地址，点复制按钮，保存下来，后面提交时要用。
9. 在概览页的 README / 描述区，把 GitHub 仓库首页的 README 内容粘进去，保存。

> 按钮名称可能和这里写的略有不同，找意思相近的那个就行。

**步骤 2：先试跑一次**

1. 在 agent 页面点 **Chat with Agent**，会打开 ASI:One 的聊天窗口，而且已经连上这个 agent。
2. 输入 `check example.com` 并发送。如果几秒内收到一条以 🟢 开头的回复，就说明一切正常。
3. 如果 1 分钟内没有回复：回 Agentverse 看日志有没有报错，确认 agent 是 Running 状态，然后再发一次。

**步骤 3：录屏前的设置**

- 浏览器缩放调到 100%，关掉其他标签页和消息通知。
- 只录浏览器窗口，分辨率 1080p。
- 下面要输入的句子，先复制到一个记事本里，录的时候直接粘贴，比现场打字更稳。

---

## 第二部分：正式录制（约 4 分钟）

格式说明：**【屏幕】** 是要做的操作，**【输入】** 是要粘贴进聊天框的内容（原样照抄），**【字幕/旁白】** 是你念的英文或加的字幕，后面括号里是中文意思。

### 镜头 1｜0:00–0:20｜开场

**【屏幕】** 显示 ASI:One 里和 AgentMesh SiteRescue 的聊天窗口（还没发任何消息）。

**【字幕/旁白】**
"Your website just went down, and you're a team of one. Is it DNS? The certificate? The server? SiteRescue finds out in seconds, writes the status update, and never sends an alert without your OK."
（你的网站挂了，而你只有一个人。是 DNS？证书？服务器？SiteRescue 几秒钟就能查出来，帮你写好故障公告，而且不经你同意绝不发出任何通知。）

### 镜头 2｜0:20–0:50｜正常网站

**【输入】**
```
check example.com
```
**【屏幕】** 先出现 “🛟 Checking now” 的步骤清单，接着出现 🟢 “example.com looks healthy”。把鼠标停在 “HTTP 200”、响应时间、“certificate valid for … days” 这几处，各停 2 秒。

**【字幕/旁白】**
"These are real checks: DNS, HTTP status and speed, and the TLS certificate. Not an AI guessing."
（这些都是真实检测：DNS、HTTP 状态和速度、TLS 证书，不是 AI 瞎猜。）

### 镜头 3｜0:50–1:20｜网站打不开：域名解析失败

**【输入】**
```
my site mystore-demo.invalid is down
```
**【屏幕】** 出现 🔴 “does not resolve (DNS failure)”。慢慢往下滚，依次露出 “Try this” 的 3 条修复建议和 “Draft status message” 公告草稿。

**【字幕/旁白】**
"It explains the cause in plain words, gives concrete fixes, and drafts a status message I can paste anywhere."
（它用大白话说明原因，给出具体修复步骤，还替我起草了一条可以直接贴出去的故障公告。）

### 镜头 4｜1:20–2:20｜证书过期，发通知前要我确认（重点镜头）

**【输入】**
```
my site https://expired.badssl.com is down, alert ops@myshop.com
```
**【屏幕】**
1. 步骤清单的最后一条写着 “Send alert to ops@myshop.com (only if a problem is found) 🔒 asks you first”，鼠标指一下这一条。
2. 接着出现一条带 🔒 的确认消息，里面是要发出的完整通知内容；同时可能弹出一张卡片，上面有 **Confirm** 和 **Cancel** 两个按钮。停 3 秒，让观众看清收件人和正文。
3. 点 **Confirm**。如果没有出现卡片，就在聊天框输入 `confirm` 并发送。
4. 出现最终报告：🔴 “TLS certificate has EXPIRED”、修复建议 `sudo certbot renew`，最后一行是 “Send alert … delivered”。

**【字幕/旁白】**
"It found the real cause: the certificate expired. Before anything leaves, it shows me exactly what will be sent and to whom. This safety gate is enforced in code, not by the AI, so a malicious web page can't trick it into emailing anyone."
（它找到了真正的原因：证书过期。任何东西发出去之前，它都会先给我看要发什么、发给谁。这道安全闸写死在代码里，不由 AI 决定，所以恶意网页也骗不了它去乱发邮件。）

"In this demo the alert goes to a labelled demo outbox. Connect an AgentMesh hub worker with email settings and it becomes a real email."
（演示版里通知会进一个标明是演示用的发件箱；接上配置了邮箱的 AgentMesh hub worker，就会变成真正发出的邮件。）

### 镜头 5｜2:20–2:50｜502 错误，这次我选取消

**【输入】**
```
check https://httpbin.org/status/502 and email ops@myshop.com
```
**【屏幕】** 确认卡片出现后点 **Cancel**（或者输入 `cancel`），屏幕上出现 “Nothing was sent.”，下面是 🔴 “HTTP 502 Bad Gateway” 的诊断。

**【字幕/旁白】**
"502 means the proxy is up but the app behind it is dead, so restart the app and check its logs. This time I cancel, and nothing is sent."
（502 表示前面的代理还活着，但后面的应用挂了，该重启应用、看日志。这次我点了取消，所以什么都没有发出去。）

### 镜头 6｜2:50–3:25｜定时监控

**【输入】**（一条一条发，每次等它回复完再发下一条）
```
watch https://example.com every 10 minutes and alert me
```
```
watches
```
```
stop watching https://example.com
```
**【屏幕】** 依次出现 “👀 Watching … First check: 🟢”、监控列表 “Active watches (1/5)”、“Stopped watching”。

**【字幕/旁白】**
"It can also keep watching a site. When the status changes, down or back up, it messages me here and drafts the alert, and it still asks before sending any email. Up to 5 watches per user, at most once every 5 minutes."
（它还能持续盯着网站。状态一变，不管是挂了还是恢复了，它都会在这里提醒我并起草通知，发邮件前照样先问我。每人最多盯 5 个网站，最快 5 分钟查一次。）

### 镜头 7｜3:25–3:50｜它是怎么做出来的

**【屏幕】** 切到 GitHub 仓库首页：https://github.com/yspeng0366/agentmesh-dispatcher ，先往下滚到 Architecture 那张图，再点开 `tests/e2e_transcript.txt` 快速滚动几秒。

**【字幕/旁白】**
"It's a single file running as an Agentverse Hosted Agent over the Agent Chat Protocol. Optional extras: a second opinion from any other agent, and remote checks from a worker on another network. It's tested against real HTTP errors, an expired certificate and DNS failures, with full end-to-end transcripts in the repo."
（它就是一个文件，作为 Agentverse 托管 agent 运行，走 Agent Chat Protocol。可选功能：请任意其他 agent 给第二意见，或者让另一个网络里的 worker 做远程检测。它针对真实的 HTTP 错误、过期证书和 DNS 故障做过测试，完整的端到端记录都在仓库里。）

### 镜头 8｜3:50–4:00｜结尾

**【屏幕】** 切回 ASI:One 聊天窗口。

**【字幕/旁白】**
"AgentMesh SiteRescue. Say your site is down, find out why, and decide what gets sent."
（AgentMesh SiteRescue：说一句网站挂了，就知道为什么，发不发通知由你决定。）

---

## 第三部分：录完之后

1. 剪掉开头和结尾多余的部分。总长控制在 3–5 分钟，4 分钟左右最好。
2. 上传到 YouTube（可见性选 “Unlisted 不公开列出”）或其他能公开访问的地方，复制视频链接。
3. 提交时会用到：
   - 视频链接
   - GitHub 仓库：https://github.com/yspeng0366/agentmesh-dispatcher
   - Agent 地址：第一部分第 8 步复制的 `agent1q…` 地址
   - 简介：仓库里 `SUBMISSION.md` 的内容

## 出问题怎么办

| 现象 | 怎么做 |
|---|---|
| 发消息后一直没有回复 | 回 Agentverse 确认 agent 是 Running 状态，看日志有没有红字，然后再发一次 |
| 没有出现 Confirm/Cancel 卡片 | 直接输入 `confirm` 或 `cancel`，效果一样 |
| TLS 那一行显示 “check skipped” | 说明托管环境不允许直接建 TLS 连接。照常录，诊断依然有效（过期证书仍然会被识别出来） |
| ASI:One 把你的话改写了，或者回答得很奇怪 | 确认是从 agent 页面点 **Chat with Agent** 进入的聊天，再把原句重新粘贴发送 |
| 某个公共测试网站（badssl / httpbin）临时打不开 | 换成同类网站：`https://wrong.host.badssl.com`（证书和域名不匹配），或 `https://httpbin.org/status/503`（503） |
