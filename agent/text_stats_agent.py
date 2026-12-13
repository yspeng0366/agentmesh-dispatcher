#!/usr/bin/env python3
"""A tiny worker uAgent (chat protocol) the Dispatcher can hire: returns real text statistics.
Env: WORKER_SEED, WORKER_PORT (8010), AGENT_ENDPOINT or mailbox, LOCAL_RESOLVE (tests)."""
import collections, json, os, re, sys
from datetime import datetime, timezone
from uuid import uuid4
from uagents import Agent, Context, Protocol
from uagents_core.contrib.protocols.chat import ChatAcknowledgement, ChatMessage, TextContent, chat_protocol_spec

kw = dict(name="text-stats-worker", seed=os.environ.get("WORKER_SEED") or sys.exit("WORKER_SEED required"),
          port=int(os.environ.get("WORKER_PORT", "8010")))
if os.environ.get("AGENT_ENDPOINT"):
    kw["endpoint"] = [os.environ["AGENT_ENDPOINT"]]
else:
    kw["mailbox"] = True
if os.environ.get("LOCAL_RESOLVE"):
    from uagents.resolver import RulesBasedResolver
    kw["resolve"] = RulesBasedResolver(json.loads(os.environ["LOCAL_RESOLVE"]))

    class _NoRegistration:  # local test mode: never register throwaway test agents on the public Almanac
        async def register(self, *a, **k):
            return None
    kw.update(registration_policy=_NoRegistration(), publish_agent_details=False, report_events=False,
              enable_agent_inspector=False)
agent = Agent(**kw)
proto = Protocol(spec=chat_protocol_spec)
STOP = set("the a an and or of to in on for is are be this that with as by it at from was".split())


@proto.on_message(ChatMessage)
async def on_msg(ctx: Context, sender: str, msg: ChatMessage):
    await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
    text = msg.text()
    words = re.findall(r"[A-Za-z][A-Za-z'-]+", text)
    top = collections.Counter(w.lower() for w in words if w.lower() not in STOP).most_common(5)
    reply = (f"text-stats: {len(words)} words, {len(text)} chars, {len(re.findall(r'[.!?]', text))} sentences; "
             f"top words: {', '.join(f'{w}({n})' for w, n in top)}")
    ctx.logger.info(f"answering {sender[:16]}…: {reply}")
    await ctx.send(sender, ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                       content=[TextContent(type="text", text=reply)]))


@proto.on_message(ChatAcknowledgement)
async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
    pass

agent.include(proto, publish_manifest=True)
if __name__ == "__main__":
    agent.run()
