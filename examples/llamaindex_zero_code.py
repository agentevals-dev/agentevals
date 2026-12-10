"""AgentEvals zero-code example for LlamaIndex.

from agentevals import trace_tool_calls, evaluate
from llama_index.core import Agent, VectorStoreIndex

index = VectorStoreIndex.from_documents([])
agent = Agent.from_index(index)
traced = trace_tool_calls(agent)
results = evaluate(agent=traced, tasks=["Summarize this document"])
print(results)
