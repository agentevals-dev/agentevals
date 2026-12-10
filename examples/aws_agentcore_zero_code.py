"""AgentEvals zero-code example for AWS AgentCore.

from agentevals import trace_tool_calls, evaluate
from aws_agent_core import AgentCore

agent = AgentCore(model="claude-3-sonnet")
traced = trace_tool_calls(agent)
results = evaluate(agent=traced, tasks=["Summarize latest AWS re:Invent announcements"])
print(results)
