#!/usr/bin/env python3
"""Runs hosted/agent.py the way Agentverse does: a pre-created `agent` is injected and the file is exec'd
with no Agent()/run() of its own. Used by e2e_run.py with DISPATCHER_IMPL=hosted."""
import json, os, sys
from uagents import Agent
from uagents.resolver import RulesBasedResolver


class _NoReg:
    async def register(self, *a, **k):
        return None


port = int(os.environ["AGENT_PORT"])
agent = Agent(name="hosted-sim", seed=os.environ["AGENT_SEED"], port=port, endpoint=[os.environ["AGENT_ENDPOINT"]],
              resolve=RulesBasedResolver(json.loads(os.environ["LOCAL_RESOLVE"])), registration_policy=_NoReg(),
              publish_agent_details=False, report_events=False, enable_agent_inspector=False)
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hosted", "agent.py")).read()
assert "Agent(" not in src.split("hosted glue")[1] and "agent.run()" not in src, "hosted file must not create/run an agent"
g = {"agent": agent, "__name__": "agentverse_hosted"}
exec(compile(src, "hosted/agent.py", "exec"), g)
agent._logger.info(f"hosted single-file dispatcher loaded; address={agent.address}")
agent.run()
