import { describe, expect, it } from 'vitest';
import { parseTraceFileForEditing, buildEditMappings, applyEditsAndSerialize } from './trace-patcher';
import { loadTraces } from './trace-loader';
import type { Invocation } from './types';

const traceId = '01'.repeat(16);
const rootId = '02'.repeat(8);
const toolId = '03'.repeat(8);
const attr = (key: string, value: string) => ({ key, value: { stringValue: value } });
const span = (id: string, attributes: ReturnType<typeof attr>[], parentSpanId?: string) => ({
  traceId, spanId: id, parentSpanId, name: 'unchanged span name',
  startTimeUnixNano: '1000000', endTimeUnixNano: '2000000',
  attributes, status: { code: 1 }, links: [{ traceId: '04'.repeat(16), spanId: '05'.repeat(8) }],
});
const root = () => span(rootId, [
  attr('gen_ai.operation.name', 'invoke_agent'),
  attr('gen_ai.input.messages', JSON.stringify([{ role: 'user', parts: [{ type: 'text', content: 'List pods' }] }])),
  attr('gen_ai.output.messages', JSON.stringify([{ role: 'assistant', parts: [{ type: 'text', content: 'Done' }] }])),
]);
const tool = (id = toolId, callId = 'call-1') => span(id, [
  attr('gen_ai.operation.name', 'execute_tool'),
  attr('gen_ai.tool.call.id', callId),
  attr('gen_ai.tool.name', 'list_pods'),
  attr('gen_ai.tool.call.arguments', JSON.stringify({ namespace: 'default' })),
  attr('gen_ai.tool.call.result', JSON.stringify({ items: [] })),
], rootId);
function invocation(): Invocation {
  return {
    invocationId: rootId,
    userContent: { role: 'user', parts: [{ text: 'List pods' }] },
    finalResponse: { role: 'model', parts: [{ text: 'Done' }] },
    intermediateData: {
      toolUses: [{ id: 'call-1', name: 'list_pods', args: { namespace: 'default' } }],
      toolResponses: [{ id: 'call-1', name: 'list_pods', response: { items: [] } }],
    },
  };
}
function document(spans = [root(), tool()]) {
  return { resourceSpans: [{ resource: { attributes: [attr('service.name', 'demo')] }, scopeSpans: [{ spans }] }] };
}
async function edit(content: string, before: Invocation, after: Invocation) {
  const parsed = parseTraceFileForEditing(content, 'trace.json');
  const mappings = buildEditMappings(await loadTraces(content), [before.invocationId]);
  return applyEditsAndSerialize(parsed, [after], mappings, [before]);
}
function getAttrs(result: string, id = toolId) {
  const parsed = parseTraceFileForEditing(result, 'trace.json');
  const raw = parsed.spanIndex.get(id)!.raw as ReturnType<typeof span>;
  return Object.fromEntries(raw.attributes.map(item => [item.key, item.value.stringValue]));
}

describe('trace tool edits', () => {
  it.each(['otlp', 'jsonl', 'jaeger'])('saves name, arguments and results in %s without changing span identity or metadata', async format => {
    const spans = [root(), tool()];
    const data = format === 'jaeger' ? { data: [{ traceID: traceId, spans: spans.map(s => ({
      traceID: s.traceId, spanID: s.spanId, operationName: s.name, startTime: 1000, duration: 1000,
      references: s.parentSpanId ? [{ refType: 'CHILD_OF', traceID: traceId, spanID: s.parentSpanId }] : [],
      tags: s.attributes.map(a => ({ key: a.key, type: 'string', value: a.value.stringValue })),
      status: s.status, links: s.links,
    })) }] } : document(spans);
    const content = JSON.stringify(data) + (format === 'jsonl' ? '\n' + JSON.stringify(document([])) : '');
    const before = invocation();
    const after = structuredClone(before);
    after.intermediateData.toolUses[0] = { ...after.intermediateData.toolUses[0], name: 'get_pods', args: { namespace: 'demo' } };
    after.intermediateData.toolResponses[0] = { ...after.intermediateData.toolResponses[0], name: 'get_pods', response: { error: 'timeout' } };
    const result = await edit(content, before, after);
    const raw = parseTraceFileForEditing(result, 'trace.json').spanIndex.get(toolId)!.raw as Record<string, unknown>;
    const attrs = format === 'jaeger'
      ? Object.fromEntries((raw.tags as { key: string; value: unknown }[]).map(a => [a.key, a.value]))
      : getAttrs(result);
    expect(attrs['gen_ai.tool.call.id']).toBe('call-1');
    expect(attrs['gen_ai.tool.name']).toBe('get_pods');
    expect(JSON.parse(attrs['gen_ai.tool.call.arguments'] as string)).toEqual({ namespace: 'demo' });
    expect(JSON.parse(attrs['gen_ai.tool.call.result'] as string)).toEqual({ error: 'timeout' });
    expect(raw.status).toEqual(spans[1].status);
    expect(raw.links).toEqual(spans[1].links);
    expect(raw.name || raw.operationName).toBe('unchanged span name');
  });

  it('matches repeated tool names and out-of-order results by call id', async () => {
    const before = invocation();
    before.intermediateData.toolUses.push({ ...before.intermediateData.toolUses[0], id: 'call-2' });
    before.intermediateData.toolResponses.unshift({ ...before.intermediateData.toolResponses[0], id: 'call-2' });
    const after = structuredClone(before);
    after.intermediateData.toolUses[1].args = { namespace: 'second' };
    after.intermediateData.toolResponses[0].response = { error: 'second failed' };
    const content = JSON.stringify(document([root(), tool(), tool('06'.repeat(8), 'call-2')]));
    const result = await edit(content, before, after);
    expect(JSON.parse(getAttrs(result)['gen_ai.tool.call.arguments'])).toEqual({ namespace: 'default' });
    expect(JSON.parse(getAttrs(result, '06'.repeat(8))['gen_ai.tool.call.arguments'])).toEqual({ namespace: 'second' });
    expect(JSON.parse(getAttrs(result, '06'.repeat(8))['gen_ai.tool.call.result'])).toEqual({ error: 'second failed' });
  });

  it('updates ADK legacy attributes alongside the canonical attributes', async () => {
    const t = tool();
    t.attributes.push(attr('gcp.vertex.agent.tool_call_args', '{}'), attr('gcp.vertex.agent.tool_response', '{}'));
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].args = { namespace: 'demo' };
    after.intermediateData.toolResponses[0].response = { error: 'failed' };
    const attrs = getAttrs(await edit(JSON.stringify(document([root(), t])), before, after));
    expect(attrs['gcp.vertex.agent.tool_call_args']).toBe(attrs['gen_ai.tool.call.arguments']);
    expect(attrs['gcp.vertex.agent.tool_response']).toBe(attrs['gen_ai.tool.call.result']);
  });

  it('edits message-only tool calls and responses without touching lookalike payload fields', async () => {
    const r = root();
    r.attributes.push(attr('gcp.vertex.agent.llm_request', JSON.stringify({ contents: [
      { role: 'model', parts: [{ functionCall: { id: 'call-1', name: 'list_pods', args: {} } }] },
      { role: 'user', parts: [{ functionResponse: { id: 'call-1', name: 'list_pods', response: { items: [] } } }] },
    ] })));
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].args = {
      functionCall: { id: 'call-1', name: 'payload data', args: {} },
    };
    after.intermediateData.toolResponses[0].response = { error: 'failed' };
    const result = await edit(JSON.stringify(document([r])), before, after);
    const request = JSON.parse(getAttrs(result, rootId)['gcp.vertex.agent.llm_request']);
    expect(request.contents[0].parts[0].functionCall.args).toEqual(after.intermediateData.toolUses[0].args);
    expect(request.contents[1].parts[0].functionResponse.response).toEqual({ error: 'failed' });
  });

  it('leaves the original parsed file unchanged across previews and a reverted edit', async () => {
    const content = JSON.stringify(document());
    const parsed = parseTraceFileForEditing(content, 'trace.json');
    const mappings = buildEditMappings(await loadTraces(content), [rootId]);
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].name = 'changed';
    after.intermediateData.toolResponses[0].name = 'changed';
    applyEditsAndSerialize(parsed, [after], mappings, [before]);
    expect(parsed.rawData).toEqual(JSON.parse(content));
    expect(JSON.parse(applyEditsAndSerialize(parsed, [before], mappings, [before]))).toEqual(JSON.parse(content));
  });

  it('rejects an edit that cannot be located instead of silently dropping it', async () => {
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].args = { namespace: 'demo' };
    await expect(edit(JSON.stringify(document([root()])), before, after)).rejects.toThrow('Cannot safely locate args');
  });
  it('edits structured OTLP argument values without replacing them with strings', async () => {
    const data = document();
    const attrs = data.resourceSpans[0].scopeSpans[0].spans[1].attributes;
    const target = attrs.find(a => a.key === 'gen_ai.tool.call.arguments')!;
    Object.assign(target, { value: { kvlistValue: { values: [attr('namespace', 'default')] } } });
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].args = { namespace: 'demo' };
    const result = await edit(JSON.stringify(data), before, after);
    const parsed = parseTraceFileForEditing(result, 'trace.json');
    const raw = parsed.spanIndex.get(toolId)!.raw as { attributes: { key: string; value: unknown }[] };
    expect(raw.attributes.find(a => a.key === 'gen_ai.tool.call.arguments')!.value).toEqual({
      kvlistValue: { values: [attr('namespace', 'demo')] },
    });
  });

  it('uses the canonical arguments field for message-only tool calls', async () => {
    const r = root();
    r.attributes.find(a => a.key === 'gen_ai.output.messages')!.value.stringValue = JSON.stringify([
      { role: 'assistant', parts: [{ type: 'tool_call', id: 'call-1', name: 'list_pods' }] },
    ]);
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].args = { namespace: 'demo' };
    const result = await edit(JSON.stringify(document([r])), before, after);
    const messages = JSON.parse(getAttrs(result, rootId)['gen_ai.output.messages']);
    expect(messages[0].parts[0].arguments).toEqual({ namespace: 'demo' });
    expect(messages[0].parts[0]).not.toHaveProperty('args');
  });

  it('maps a tool-only turn even when no model span carries message attributes', async () => {
    const r = root();
    r.attributes = [attr('gen_ai.operation.name', 'invoke_agent')];
    const before = invocation(), after = structuredClone(before);
    after.intermediateData.toolUses[0].args = { namespace: 'demo' };
    const result = await edit(JSON.stringify(document([r, tool()])), before, after);
    expect(JSON.parse(getAttrs(result)['gen_ai.tool.call.arguments'])).toEqual({ namespace: 'demo' });
  });

});
