#!/usr/bin/env python3
"""Local test user: a second uAgent that talks to SiteRescue over the Agent Chat Protocol,
plays scripted scenarios, answers the confirmation prompts, and writes a transcript.

SCENARIOS = [{"name": str, "steps": [step, ...]}], each step one of:
  {"say": text, "decision": "confirm"|"cancel"|"card-confirm"|None, "ends": 1}  send text, wait for `ends` end-sessions
  {"wait": "end", "decision": ...}                                            wait for an unsolicited end-session (watch alert)
  {"http": url}                                                               GET a URL (e.g. flip the test site down)
"""
import json, os, sys, time, urllib.request
from datetime import datetime, timezone
from uuid import uuid4
from uagents import Agent, Context
from uagents.resolver import RulesBasedResolver
from uagents_core.contrib.protocols.chat import (ChatAcknowledgement, ChatMessage, EndSessionContent,
                                                  MetadataContent, TextContent)


async def _noop():
    return None


DISP = os.environ["DISPATCHER_ADDRESS"]
SCEN = json.loads(os.environ["SCENARIOS"])
OUT = os.environ["TRANSCRIPT"]
agent = Agent(name="e2e-user", seed=os.environ["CLIENT_SEED"], port=int(os.environ["CLIENT_PORT"]),
              endpoint=[f"http://127.0.0.1:{os.environ['CLIENT_PORT']}/submit"],
              resolve=RulesBasedResolver(json.loads(os.environ["LOCAL_RESOLVE"])),
              registration_policy=type("NoReg", (), {"register": lambda self, *a, **k: _noop()})(),
              publish_agent_details=False, report_events=False, enable_agent_inspector=False)

state = {"s": 0, "k": 0, "ends_left": 0, "t0": time.time(), "decision": None, "checks": []}


def log(line):
    stamp = f"[+{time.time() - state['t0']:6.1f}s]"
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(f"{stamp} {line}\n")
    print(stamp, line, flush=True)


async def say(ctx, text):
    log(f"USER → SiteRescue: {text}")
    await ctx.send(DISP, ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                     content=[TextContent(type="text", text=text)]))


async def next_step(ctx):
    while True:
        if state["s"] >= len(SCEN):
            log("=== all scenarios finished ===")
            os._exit(0)
        sc = SCEN[state["s"]]
        if state["k"] == 0:
            log("")
            log(f"=== Scenario {state['s'] + 1}: {sc['name']} ===")
        if state["k"] >= len(sc["steps"]):
            state["s"] += 1
            state["k"] = 0
            continue
        st = sc["steps"][state["k"]]
        state["k"] += 1
        if "http" in st:
            body = urllib.request.urlopen(st["http"], timeout=5).read().decode()
            log(f"(test harness: GET {st['http'].split('/', 3)[-1]} -> {body})")
            continue
        state["decision"] = st.get("decision")
        state["ends_left"] = st.get("ends", 1)
        if "say" in st:
            await say(ctx, st["say"])
        else:
            log("(waiting for the agent to report on its own…)")
        return


@agent.on_event("startup")
async def go(ctx: Context):
    log(f"test user address {agent.address}; SiteRescue {DISP}")
    await next_step(ctx)


@agent.on_message(ChatAcknowledgement)
async def ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
    pass


@agent.on_message(ChatMessage)
async def got(ctx: Context, sender: str, msg: ChatMessage):
    await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
    end, card = False, None
    for c in msg.content:
        if isinstance(c, TextContent):
            log("SITERESCUE → user:\n    " + c.text.replace("\n", "\n    "))
        elif isinstance(c, MetadataContent) and c.metadata.get("requires_card_interaction") == "true":
            card = json.loads(c.metadata["card_payload"])
            log(f"    [ASI interactive card: kind={c.metadata['card_kind']} title={card['title']!r} "
                f"rows={[r['label'] + '=' + r['value'][:40] for r in card['summary_rows']]}]")
        elif isinstance(c, EndSessionContent):
            end = True
    if card:
        d = state["decision"]
        if d == "card-confirm":  # what ASI:One sends on a direct @mention card click
            await say(ctx, json.dumps(card["approve_cta"]["selection"]))
        elif d in ("confirm", "cancel"):
            await say(ctx, d)
    if end:
        state["ends_left"] -= 1
        if state["ends_left"] <= 0:
            await next_step(ctx)


if __name__ == "__main__":
    agent.run()
