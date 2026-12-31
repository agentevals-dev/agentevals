import type { Trace, Span, Invocation, ParsedTraceFile, SpanEditMapping, SpanLocationRef } from './types';
import { USER_ROLES, ASSISTANT_ROLES } from './trace-helpers';
import { pairToolResponses } from './toolPairing';

interface OtlpValue {
  stringValue?: string;
  intValue?: string | number;
  doubleValue?: number;
  boolValue?: boolean;
  arrayValue?: { values?: OtlpValue[] };
  kvlistValue?: { values?: RawAttr[] };
}

interface RawAttr {
  key: string;
  value?: OtlpValue;
}

interface RawTag {
  key: string;
  value?: unknown;
}

interface RawSpan {
  spanId?: string;
  spanID?: string;
  attributes?: RawAttr[];
  events?: { attributes?: RawAttr[] }[];
  tags?: RawTag[];
}

interface RawScopeSpans {
  spans?: RawSpan[];
}

interface RawOtlp {
  spanId?: string;
  resourceSpans?: { scopeSpans?: RawScopeSpans[]; instrumentationLibrarySpans?: RawScopeSpans[] }[];
  batches?: { scopeSpans?: RawScopeSpans[]; instrumentationLibrarySpans?: RawScopeSpans[] }[];
}

const ADK_REQUEST_KEY = 'gcp.vertex.agent.llm_request';
const ADK_RESPONSE_KEY = 'gcp.vertex.agent.llm_response';

/**
 * Parse a trace file so its message attributes can be patched in place.
 *
 * Accepts Jaeger JSON, an OTLP/JSON document (``resourceSpans``), and JSONL whose lines are OTLP
 * export requests (the Collector file exporter, live session exports) or bare OTLP spans. Every
 * raw span object is indexed by span id, so patches edit the original structure.
 */
export function parseTraceFileForEditing(content: string, fileName: string): ParsedTraceFile {
  const trimmed = content.trim();
  const spanIndex = new Map<string, SpanLocationRef>();

  const whole = parseJson(trimmed);
  const jaeger = whole as { data?: { spans?: RawSpan[] }[] } | undefined;

  if (jaeger && typeof jaeger === 'object' && !Array.isArray(jaeger) && Array.isArray(jaeger.data)) {
    for (const trace of jaeger.data) {
      for (const span of trace.spans || []) {
        if (span.spanID) spanIndex.set(span.spanID, { raw: span });
      }
    }
    return { format: 'jaeger', fileName, rawData: whole, spanIndex };
  }

  if (whole !== undefined) {
    indexOtlp(whole as RawOtlp, spanIndex);
    return { format: 'otlp-json', fileName, rawData: whole, spanIndex };
  }

  const lines = trimmed.split('\n').filter(l => l.trim()).map(line => JSON.parse(line) as RawOtlp);
  lines.forEach(line => indexOtlp(line, spanIndex));
  return { format: 'otlp-jsonl', fileName, rawData: lines, spanIndex };
}

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function indexOtlp(value: RawOtlp | null, spanIndex: Map<string, SpanLocationRef>): void {
  if (!value || typeof value !== 'object') return;
  const resources = value.resourceSpans || value.batches;
  if (Array.isArray(resources)) {
    for (const rs of resources) {
      for (const ss of rs.scopeSpans || rs.instrumentationLibrarySpans || []) {
        for (const span of ss.spans || []) {
          if (span.spanId) spanIndex.set(span.spanId, { raw: span });
        }
      }
    }
  } else if (value.spanId) {
    spanIndex.set(value.spanId, { raw: value });
  }
}

const MESSAGE_KEYS = {
  user: ['gen_ai.input.messages', 'gen_ai.prompt', 'gen_ai.request.messages'],
  response: ['gen_ai.output.messages', 'gen_ai.completion', 'gen_ai.response.messages'],
};
const INDEXED_PREFIX = { user: 'gen_ai.prompt.', response: 'gen_ai.completion.' };

type Field = 'user' | 'response';

function isModelCall(span: Span): boolean {
  return (
    !!span.tags[ADK_REQUEST_KEY] ||
    !!span.tags[ADK_RESPONSE_KEY] ||
    [...MESSAGE_KEYS.user, ...MESSAGE_KEYS.response].some(key => !!span.tags[key]) ||
    span.tags['gen_ai.prompt.0.content'] !== undefined ||
    span.tags['gen_ai.completion.0.content'] !== undefined
  );
}

/** Messages on the span itself win over its model calls, as in the backend. */
function carries(span: Span, field: Field): boolean {
  return span.tags[MESSAGE_KEYS[field][0]] !== undefined;
}

/**
 * Edit targets for every span that can anchor a turn, keyed by span id (the ``invocationId``
 * the backend reports). A span's target is the first and last innermost model call in its
 * subtree: like the backend, a wrapper call defers to the provider call inside it, so agent,
 * workflow and bare root anchors all edit the content the backend reads.
 */
export function buildEditMappings(traces: Trace[], invocationIds?: string[]): SpanEditMapping[] {
  const wanted = invocationIds && new Set(invocationIds);
  const mappings: SpanEditMapping[] = [];

  for (const trace of traces) {
    const range = new Map<string, { first: Span; last: Span }>();
    const order: Span[] = [];
    const stack: Span[] = [...trace.rootSpans];
    while (stack.length > 0) {
      const span = stack.pop()!;
      order.push(span);
      stack.push(...span.children);
    }
    for (let i = order.length - 1; i >= 0; i--) {
      const span = order[i];
      let first: Span | undefined;
      let last: Span | undefined;
      for (const child of span.children) {
        const r = range.get(child.spanId);
        if (!r) continue;
        if (!first || r.first.startTime < first.startTime) first = r.first;
        if (!last || r.last.startTime > last.startTime) last = r.last;
      }
      if (!first && isModelCall(span)) first = last = span;
      if (first && last) range.set(span.spanId, { first, last });
    }

    const byId = new Map(order.map(span => [span.spanId, span]));
    for (const [spanId, anchor] of byId) {
      if (wanted && !wanted.has(spanId)) continue;
      const targets = range.get(spanId);
      if (!targets && !wanted) continue;
      const { first, last } = targets || { first: anchor, last: anchor };
      const spanIds: string[] = [];
      const descendants = [anchor];
      while (descendants.length) {
        const child = descendants.pop()!;
        spanIds.push(child.spanId);
        descendants.push(...child.children.slice().reverse());
      }
      mappings.push({
        spanIds,
        invocationId: spanId,
        userInputSpanId: carries(anchor, 'user') ? spanId : first.spanId,
        finalResponseSpanId: carries(anchor, 'response') ? spanId : last.spanId,
      });
    }
  }

  return mappings;
}

export function applyEditsAndSerialize(
  parsedFile: ParsedTraceFile,
  invocations: Invocation[],
  editMappings: SpanEditMapping[],
  originals: Invocation[] = [],
): string {
  parsedFile = parseTraceFileForEditing(serialize(parsedFile), parsedFile.fileName);
  const originalById = new Map(originals.map(inv => [inv.invocationId, inv]));
  const mappingByInvId = new Map(editMappings.map(m => [m.invocationId, m]));

  for (const inv of invocations) {
    const mapping = mappingByInvId.get(inv.invocationId);
    const original = originalById.get(inv.invocationId);
    if (!mapping) {
      if (original && JSON.stringify(original) !== JSON.stringify(inv)) {
        throw new Error('Cannot locate this invocation in the original trace.');
      }
      continue;
    }
    if (original) patchTools(parsedFile, mapping, original, inv);

    const userText = inv.userContent?.parts?.[0]?.text;
    const responseText = inv.finalResponse?.parts?.[0]?.text;

    if (userText !== undefined && (!original || userText !== original.userContent?.parts?.[0]?.text)) {
      patchSpan(parsedFile, mapping.userInputSpanId, 'user', userText);
    }
    if (responseText !== undefined && (!original || responseText !== original.finalResponse?.parts?.[0]?.text)) {
      patchSpan(parsedFile, mapping.finalResponseSpanId, 'response', responseText);
    }
  }

  return serialize(parsedFile);
}

interface AttrStore {
  get(key: string): unknown;
  set(key: string, value: unknown): void;
}

function otlpStore(rawSpan: RawSpan): AttrStore {
  // Span attributes first, then span event attributes (some frameworks put messages in events).
  const lists = [rawSpan.attributes, ...(rawSpan.events || []).map(e => e.attributes)].filter(
    (attrs): attrs is RawAttr[] => Array.isArray(attrs)
  );
  const find = (key: string) => {
    for (const attrs of lists) {
      const attr = attrs.find(a => a.key === key);
      if (attr) return attr;
    }
    return undefined;
  };
  return {
    get: key => decodeValue(find(key)?.value),
    set: (key, value) => {
      for (const attrs of lists) {
        for (const attr of attrs) {
          if (attr.key === key) attr.value = encodeValue(value);
        }
      }
    },
  };
}

function jaegerStore(rawSpan: RawSpan): AttrStore {
  const tags: RawTag[] = Array.isArray(rawSpan.tags) ? rawSpan.tags : [];
  return {
    get: key => tags.find(t => t.key === key)?.value,
    set: (key, value) => {
      const tag = tags.find(t => t.key === key);
      if (tag) tag.value = value;
    },
  };
}

function decodeValue(value: OtlpValue | undefined): unknown {
  if (!value) return undefined;
  if (value.stringValue !== undefined) return value.stringValue;
  if (value.intValue !== undefined) return value.intValue;
  if (value.doubleValue !== undefined) return value.doubleValue;
  if (value.boolValue !== undefined) return value.boolValue;
  if (value.arrayValue) return (value.arrayValue.values || []).map(decodeValue);
  if (value.kvlistValue) return Object.fromEntries(
    (value.kvlistValue.values || []).map(attr => [attr.key, decodeValue(attr.value)]),
  );
}

function encodeValue(value: unknown): OtlpValue {
  if (typeof value === 'string') return { stringValue: value };
  if (typeof value === 'boolean') return { boolValue: value };
  if (typeof value === 'number') return { doubleValue: value };
  if (Array.isArray(value)) return { arrayValue: { values: value.map(encodeValue) } };
  if (isRecord(value)) return { kvlistValue: {
    values: Object.entries(value).map(([key, item]) => ({ key, value: encodeValue(item) })),
  } };
  return {};
}

function jsonValue(value: unknown): unknown {
  if (typeof value !== 'string') return value;
  try { return JSON.parse(value); } catch { return value; }
}

function writeValue(store: AttrStore, key: string, value: unknown): boolean {
  const old = store.get(key);
  if (old === undefined) return false;
  store.set(key, typeof old === 'string' && typeof value !== 'string' ? JSON.stringify(value) : value);
  return true;
}

function patchTools(file: ParsedTraceFile, mapping: SpanEditMapping, before: Invocation, after: Invocation): void {
  const calls = before.intermediateData?.toolUses || [];
  const responses = before.intermediateData?.toolResponses || [];
  const paired = pairToolResponses(calls, responses);
  const updatedResponses = pairToolResponses(after.intermediateData.toolUses, after.intermediateData.toolResponses);
  calls.forEach((call, index) => {
    const updated = after.intermediateData.toolUses[index];
    const response = paired[index];
    const updatedResponse = updatedResponses[index];
    if (!updated || updated.id !== call.id) throw new Error('Tool call identities must be preserved.');
    const changes = {
      name: call.name !== updated.name,
      args: JSON.stringify(call.args) !== JSON.stringify(updated.args),
      response: JSON.stringify(response?.response) !== JSON.stringify(updatedResponse?.response),
    };
    if (!Object.values(changes).some(Boolean)) return;
    const found = { name: false, args: false, response: false };
    const uniqueName = calls.filter(other => other.name === call.name).length === 1;
    const matches = (id: unknown, name: unknown) =>
      call.id && id ? id === call.id : uniqueName && name === call.name;
    const spans = mapping.spanIds.map(id => file.spanIndex.get(id)?.raw as RawSpan).filter(Boolean);
    const toolSpans = spans.filter(raw => {
      const store = file.format === 'jaeger' ? jaegerStore(raw) : otlpStore(raw);
      return store.get('gen_ai.operation.name') === 'execute_tool';
    });
    for (const raw of spans) {
      const store = file.format === 'jaeger' ? jaegerStore(raw) : otlpStore(raw);
      if (toolSpans.includes(raw) && matches(store.get('gen_ai.tool.call.id'), store.get('gen_ai.tool.name'))) {
        if (changes.name) found.name = writeValue(store, 'gen_ai.tool.name', updated.name) || found.name;
        for (const key of ['gen_ai.tool.call.arguments', 'gcp.vertex.agent.tool_call_args']) {
          if (!changes.args) continue;
          const old = jsonValue(store.get(key));
          const value = !isRecord(old) && Object.keys(updated.args).length === 1 && 'value' in updated.args
            ? updated.args.value : updated.args;
          found.args = writeValue(store, key, value) || found.args;
        }
        for (const key of ['gen_ai.tool.call.result', 'gcp.vertex.agent.tool_response']) {
          if (!changes.response || !updatedResponse) continue;
          const old = jsonValue(store.get(key));
          const value = !isRecord(old) && Object.keys(updatedResponse.response).length === 1 && 'result' in updatedResponse.response
            ? updatedResponse.response.result : updatedResponse.response;
          found.response = writeValue(store, key, value) || found.response;
        }
      }
      // A model may repeat a call and its result in later requests in the same turn.
      for (const key of [...MESSAGE_KEYS.user, ...MESSAGE_KEYS.response, ADK_REQUEST_KEY, ADK_RESPONSE_KEY]) {
        const value = store.get(key);
        if (value === undefined) continue;
        const data = jsonValue(value);
        if (typeof data !== 'object' || data === null) continue;
        const visit = (node: unknown): void => {
          if (Array.isArray(node)) { node.forEach(visit); return; }
          if (!isRecord(node)) return;
          const fc = node.functionCall || node.function_call;
          const fr = node.functionResponse || node.function_response;
          const request = isRecord(fc) ? fc : node.type === 'tool_call' ? node : undefined;
          const result = isRecord(fr) ? fr : node.type === 'tool_call_response' ? node : undefined;
          if (request && matches(request.id, request.name)) {
            if (changes.name) { request.name = updated.name; found.name = true; }
            if (changes.args) {
              request[request === node ? 'arguments' : 'args'] = updated.args;
              found.args = true;
            }
          }
          if (result && matches(result.id, result.name)) {
            if (changes.name) { result.name = updated.name; found.name = true; }
            if (changes.response && updatedResponse) { result.response = updatedResponse.response; found.response = true; }
          }
          for (const key of ['contents', 'content', 'parts', 'messages']) visit(node[key]);
        };
        visit(data);
        store.set(key, typeof value === 'string' ? JSON.stringify(data) : data);
      }
    }
    const missing = (Object.keys(changes) as Array<keyof typeof changes>).filter(key => changes[key] && !found[key]);
    if (missing.length) throw new Error(
      'Cannot safely locate ' + missing.join(', ') + ' for tool ' + call.name + ' in this trace.',
    );
  });
}

/** Patch every representation of the message the span carries, so the file stays consistent
 * whichever one a reader prefers. */
function patchSpan(parsedFile: ParsedTraceFile, spanId: string, field: Field, newText: string): void {
  const locRef = parsedFile.spanIndex.get(spanId);
  if (!locRef) return;
  const raw = locRef.raw as RawSpan;
  const store = parsedFile.format === 'jaeger' ? jaegerStore(raw) : otlpStore(raw);

  for (const key of MESSAGE_KEYS[field]) {
    const value = store.get(key);
    if (typeof value !== 'string') continue;
    const patched = patchJson(value, data => patchGenAIJsonValue(data, field, newText));
    if (patched !== null) store.set(key, patched);
  }

  const adkKey = field === 'user' ? ADK_REQUEST_KEY : ADK_RESPONSE_KEY;
  const adkValue = store.get(adkKey);
  if (typeof adkValue === 'string') {
    const patched = patchJson(adkValue, data => patchAdkJsonValue(data, field, newText));
    if (patched !== null) store.set(adkKey, patched);
  }

  patchIndexed(store, field, newText);
}

/** OpenLLMetry style ``gen_ai.prompt.N.role`` / ``.content``: the last message with a matching role. */
function patchIndexed(store: AttrStore, field: Field, newText: string): void {
  const prefix = INDEXED_PREFIX[field];
  const roles = field === 'user' ? USER_ROLES : ASSISTANT_ROLES;
  let target: number | null = null;
  for (let n = 0; store.get(`${prefix}${n}.role`) !== undefined || store.get(`${prefix}${n}.content`) !== undefined; n++) {
    const role = store.get(`${prefix}${n}.role`);
    const roleMatches = role === undefined || (typeof role === 'string' && roles.includes(role));
    if (roleMatches && typeof store.get(`${prefix}${n}.content`) === 'string') {
      target = n;
    }
  }
  if (target !== null) store.set(`${prefix}${target}.content`, newText);
}

type JsonRecord = Record<string, unknown>;

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function textParts(parts: unknown): JsonRecord[] {
  return Array.isArray(parts) ? parts.filter((p): p is JsonRecord => isRecord(p) && p.text !== undefined) : [];
}

function roleOf(msg: unknown): string {
  return isRecord(msg) && typeof msg.role === 'string' ? msg.role : '';
}

function patchJson(jsonStr: string, patch: (data: unknown) => string): string | null {
  try {
    return patch(JSON.parse(jsonStr));
  } catch {
    return null;
  }
}

function patchAdkJsonValue(data: unknown, field: 'user' | 'response', newText: string): string {
  if (!isRecord(data)) return JSON.stringify(data);
  if (field === 'user') {
    const contents = data.contents;
    if (Array.isArray(contents)) {
      for (let i = contents.length - 1; i >= 0; i--) {
        const content = contents[i];
        if (isRecord(content) && content.role === 'user') {
          const parts = textParts(content.parts);
          if (parts.length > 0) {
            parts[0].text = newText;
            break;
          }
        }
      }
    }
  } else {
    const parts = isRecord(data.content) ? textParts(data.content.parts) : [];
    if (parts.length > 0) {
      parts[0].text = newText;
    }
  }

  return JSON.stringify(data);
}

function hasText(msg: unknown): boolean {
  if (!isRecord(msg)) return false;
  if (typeof msg.content === 'string' && msg.content) return true;
  if (Array.isArray(msg.content) && msg.content.some(item => isRecord(item) && item.text)) return true;
  return Array.isArray(msg.parts) && msg.parts.some(p => isRecord(p) && p.type === 'text');
}

function patchGenAIJsonValue(data: unknown, field: 'user' | 'response', newText: string): string {
  if (!Array.isArray(data)) return JSON.stringify(data);
  // A tool request has no text to replace; leave it rather than invent an answer.
  if (field === 'response' && !data.some(msg => ASSISTANT_ROLES.includes(roleOf(msg)) && hasText(msg))) {
    return JSON.stringify(data);
  }

  const targetRoles = field === 'user' ? USER_ROLES : ASSISTANT_ROLES;

  for (let i = data.length - 1; i >= 0; i--) {
    const msg = data[i];
    if (!isRecord(msg) || !targetRoles.includes(roleOf(msg))) continue;

    if (typeof msg.content === 'string') {
      msg.content = newText;
      break;
    }
    if (Array.isArray(msg.content)) {
      const textItem = msg.content.find(item => isRecord(item) && item.text);
      if (isRecord(textItem)) {
        textItem.text = newText;
        break;
      }
    }
    if (Array.isArray(msg.parts)) {
      const textPart = msg.parts.find(p => isRecord(p) && p.type === 'text');
      if (isRecord(textPart)) {
        textPart.content = newText;
        break;
      }
    }
    msg.content = newText;
    break;
  }

  return JSON.stringify(data);
}

function serialize(parsedFile: ParsedTraceFile): string {
  if (parsedFile.format === 'otlp-jsonl') {
    return (parsedFile.rawData as unknown[]).map(line => JSON.stringify(line)).join('\n');
  }
  if (parsedFile.format === 'otlp-json') {
    return JSON.stringify(parsedFile.rawData);
  }
  return JSON.stringify(parsedFile.rawData, null, 2);
}
