#!/usr/bin/env python3
"""
邮件网关（L5）：给"只会收发邮件"的 agent，或者想用邮件远程下指令的你自己。

  入站：轮询一个专用收件箱（IMAP），主题形如  [mesh] 标题   正文 = 指令
        发件人必须在白名单里（MESH_MAIL_ALLOW），否则丢弃——防止陌生人往你的 agent 网络塞任务。
  出站：任务完成后把结果回信给发件人（SMTP）。

环境变量：
  MESH_HUB, MESH_TOKEN（该网关自己的 agent token，需要 dispatch 能力）
  IMAP_HOST, IMAP_USER, IMAP_PASS, SMTP_HOST, SMTP_PORT(465), MESH_MAIL_ALLOW=a@x.com,b@y.com
运行：python3 email_gateway.py
"""
import email, imaplib, json, os, smtplib, sys, time
from email.header import decode_header, make_header
from email.mime.text import MIMEText

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "clients"))
from mesh_client import Mesh  # noqa: E402

ALLOW = {x.strip().lower() for x in os.environ.get("MESH_MAIL_ALLOW", "").split(",") if x.strip()}


def text_of(msg):
    if msg.is_multipart():
        for p in msg.walk():
            if p.get_content_type() == "text/plain":
                return p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "replace")
        return ""
    return msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")


def parse(raw):
    """纯函数，便于测试：返回 (sender, title, instructions, message_id) 或 None"""
    msg = email.message_from_bytes(raw)
    subj = str(make_header(decode_header(msg.get("Subject", ""))))
    sender = email.utils.parseaddr(msg.get("From", ""))[1].lower()
    if not subj.lower().startswith("[mesh]"):
        return None
    if not ALLOW or sender not in ALLOW:  # fail closed: empty allowlist accepts nobody
        return None
    return sender, subj[6:].strip(), text_of(msg).strip(), msg.get("Message-ID", "")


def reply(to, subject, body):
    m = MIMEText(body, "plain", "utf-8")
    m["Subject"], m["From"], m["To"] = subject, os.environ["IMAP_USER"], to
    with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 465))) as s:
        s.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
        s.send_message(m)


def main():
    mesh = Mesh(os.environ["MESH_HUB"], os.environ["MESH_TOKEN"])
    pending = {}  # task_id -> sender
    while True:
        try:
            im = imaplib.IMAP4_SSL(os.environ["IMAP_HOST"])
            im.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
            im.select("INBOX")
            _, ids = im.search(None, "UNSEEN")
            for i in ids[0].split():
                _, data = im.fetch(i, "(RFC822)")
                p = parse(data[0][1])
                if not p:
                    continue
                sender, title, instr, mid = p
                r = mesh.dispatch(title, instr, idempotency_key="mail:" + mid)
                pending[r["task"]["id"]] = (sender, title)
            im.logout()
        except Exception as e:
            print("[mail] inbound error", e, flush=True)
        for tid, (sender, title) in list(pending.items()):
            t = mesh.status(tid).get("task") or {}
            if t.get("status") in ("done", "failed"):
                try:
                    reply(sender, f"Re: [mesh] {title} -> {t['status']}",
                          json.dumps(t.get("result") or t.get("error"), ensure_ascii=False, indent=2))
                    pending.pop(tid)
                except Exception as e:
                    print("[mail] reply error", e, flush=True)
        time.sleep(30)


if __name__ == "__main__":
    main()
