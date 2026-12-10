"""AgentEvals zero-code example for CrewAI.

from agentevals import trace_tool_calls, evaluate
from crewai import Agent

researcher = Agent(role="Researcher", goal="Research multimodal AI", backstory="AI researcher")
traced = trace_tool_calls(researcher)
results = evaluate(agent=traced, tasks=["Latest multimodal AI developments?"])
print(results)
