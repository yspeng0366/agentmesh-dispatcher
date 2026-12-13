#!/usr/bin/env python3
"""Local test user: a second uAgent that talks to the Dispatcher over the Agent Chat Protocol,
plays scripted scenarios, auto-answers the approval prompts, and writes a transcript."""
import json, os, sys, time
from datetime import datetime, timezone
from uuid import uuid4
from uagents import Agent, Context
from uagents.resolver import RulesBasedResolver
from uagents_core.contrib.protocols.chat import (ChatAcknowledgement, ChatMessage, EndSessionContent,
                                                  MetadataContent, TextContent)

async def _noop():
    return None


DISP = os.environ["DISPATCHER_ADDRESS"]
SCEN = json.loads(os.environ["SCENARIOS"])  # [{"name","text","decision": "confirm"|"cancel"|"card-confirm"|null}]
OUT = os.environ["TRANSCRIPT"]
agent = Agent(name="e2e-user", seed=os.environ["CLIENT_SEED"], port=int(os.environ["CLIENT_PORT"]),
              endpoint=[f"http://127.0.0.1:{os.environ['CLIENT_PORT']}/submit"],
              resolve=RulesBasedResolver(json.loads(os.environ["LOCAL_RESOLVE"])),
              registration_policy=type("NoReg", (), {"register": lambda self, *a, **k: _noop()})(),
              publish_agent_details=False, report_events=False, enable_agent_inspector=False)



state = {"i": 0, "t0": time.time()}


def log(line):
    stamp = f"[+{time.time() - state['t0']:6.1f}s]"
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(f"{stamp} {line}\n")
    print(stamp, line, flush=True)


async def say(ctx, text):
    log(f"USER → dispatcher: {text}")
    await ctx.send(DISP, ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                     content=[TextContent(type="text", text=text)]))


async def start_scenario(ctx):
    if state["i"] >= len(SCEN):
        log("=== all scenarios finished ===")
        os._exit(0)
    s = SCEN[state["i"]]
    log("")
    log(f"=== Scenario {state['i'] + 1}: {s['name']} ===")
    await say(ctx, s["text"])


@agent.on_event("startup")
async def go(ctx: Context):
    log(f"test user address {agent.address}; dispatcher {DISP}")
    await start_scenario(ctx)


@agent.on_message(ChatAcknowledgement)
async def ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
    pass


@agent.on_message(ChatMessage)
async def got(ctx: Context, sender: str, msg: ChatMessage):
    await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
    end, card = False, None
    for c in msg.content:
        if isinstance(c, TextContent):
            log("DISPATCHER → user:\n    " + c.text.replace("\n", "\n    "))
        elif isinstance(c, MetadataContent) and c.metadata.get("requires_card_interaction") == "true":
            card = json.loads(c.metadata["card_payload"])
            log(f"    [ASI interactive card: kind={c.metadata['card_kind']} title={card['title']!r} "
                f"rows={[r['label'] + '=' + r['value'][:40] for r in card['summary_rows']]}]")
        elif isinstance(c, EndSessionContent):
            end = True
    if card:
        d = SCEN[state["i"]].get("decision")
        if d == "card-confirm":  # what ASI:One sends on a direct @mention card click
            await say(ctx, json.dumps(card["approve_cta"]["selection"]))
        elif d in ("confirm", "cancel"):
            await say(ctx, d)
    if end:
        state["i"] += 1
        await start_scenario(ctx)


if __name__ == "__main__":
    agent.run()
