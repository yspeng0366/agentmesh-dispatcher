#!/usr/bin/env python3
"""
AgentMesh SiteRescue - website incident responder as a uAgents mailbox agent speaking the
Agent Chat Protocol (AgentChatProtocol 0.3.0). Engine: dispatcher_core.py.

Env:
  AGENT_SEED            secret seed phrase -> stable agent address (required in production)
  ASI1_API_KEY          optional; enables the ASI:One LLM planner/summarizer (rule-based fallback otherwise)
  MESH_HUB, MESH_TOKEN  optional AgentMesh hub + this agent's token (caps: dispatch); enables remote checks from hub workers
  MESH_APPROVER_TOKEN   optional separate hub identity with the `approve` cap; used ONLY after the chat user confirms
  AGENT_PORT (8000), AGENT_MAILBOX (1), AGENT_ENDPOINT (unset -> mailbox), LOCAL_RESOLVE (JSON {address: endpoint}, tests)
  STEP_TIMEOUT (120), AGENT_TIMEOUT (45), HTTP_TIMEOUT (10), SLOW_MS (3000)
Run:  python3 agent/dispatcher.py
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from uuid import uuid4

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from uagents import Agent, Context, Protocol  # noqa: E402
from uagents_core.contrib.protocols.chat import (  # noqa: E402
    ChatAcknowledgement, ChatMessage, EndSessionContent, MetadataContent, TextContent, chat_protocol_spec)

import dispatcher_core as core  # noqa: E402

SEED = os.environ.get("AGENT_SEED")
if not SEED:
    sys.exit("AGENT_SEED is required (any long random phrase; it determines the agent address - keep it secret)")

kw = dict(name="agentmesh-siterescue", seed=SEED, port=int(os.environ.get("AGENT_PORT", "8000")))
if os.environ.get("AGENT_ENDPOINT"):
    kw["endpoint"] = [os.environ["AGENT_ENDPOINT"]]
else:
    kw["mailbox"] = os.environ.get("AGENT_MAILBOX", "1") == "1"
    kw["publish_agent_details"] = True
if os.environ.get("LOCAL_RESOLVE"):
    from uagents.resolver import RulesBasedResolver
    kw["resolve"] = RulesBasedResolver(json.loads(os.environ["LOCAL_RESOLVE"]))

    class _NoRegistration:  # local test mode: never register throwaway test agents on the public Almanac
        async def register(self, *a, **k):
            return None
    kw.update(registration_policy=_NoRegistration(), publish_agent_details=False, report_events=False,
              enable_agent_inspector=False)
readme = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "README.md")
if os.path.exists(readme):
    kw["readme_path"] = readme

agent = Agent(**kw)
chat = Protocol(spec=chat_protocol_spec)
LOCK = asyncio.Lock()


def engine(ctx):
    return core.Engine(ctx.storage, self_address=agent.address)


async def deliver(ctx: Context, outbox):
    for m in outbox:
        content = [TextContent(type="text", text=m["text"])]
        if m.get("card"):
            content.append(MetadataContent(type="metadata", metadata=core.card_metadata(m["card"])))
        if m.get("end"):
            content.append(EndSessionContent(type="end-session"))
        try:
            await ctx.send(m["to"], ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(), content=content))
        except Exception as e:  # delivery problems are logged; step timeouts handle unreachable workers
            ctx.logger.warning(f"send to {m['to'][:20]} failed: {e}")


async def run(ctx, fn, *a):
    async with LOCK:  # engine calls do blocking I/O -> thread, but one at a time (storage consistency)
        return await asyncio.to_thread(fn, *a)


@chat.on_message(ChatMessage)
async def on_chat(ctx: Context, sender: str, msg: ChatMessage):
    await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
    text = msg.text()
    ctx.logger.info(f"<- {sender[:20]}…: {text[:120]!r}")
    e = engine(ctx)
    try:
        if e.is_pending_agent(sender):
            out = await run(ctx, e.on_agent_reply, sender, text)
        else:
            out = await run(ctx, e.on_user_message, sender, text, str(msg.msg_id))
    except Exception as err:
        ctx.logger.exception("engine error")
        out = [{"to": sender, "kind": "user", "text": f"Sorry - internal error: {type(err).__name__}: {err}", "end": True}]
    await deliver(ctx, out)


@chat.on_message(ChatAcknowledgement)
async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
    pass


@agent.on_interval(period=float(os.environ.get("TICK_SECONDS", "2")))
async def tick(ctx: Context):
    out = await run(ctx, engine(ctx).tick)
    if out:
        await deliver(ctx, out)


@agent.on_event("startup")
async def hello(ctx: Context):
    ctx.logger.info(f"{core.AGENT_NAME} v{core.VERSION} address={agent.address} "
                    f"planner={'asi1' if os.environ.get('ASI1_API_KEY') else 'rules'} "
                    f"hub={'on' if core.Hub().enabled else 'off'} approver={'on' if os.environ.get('MESH_APPROVER_TOKEN') else 'off'}")


agent.include(chat, publish_manifest=True)

if __name__ == "__main__":
    agent.run()
