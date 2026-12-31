import type { Invocation, ParsedTraceFile, SpanEditMapping, SpanLocationRef } from './types';
import { USER_ROLES, ASSISTANT_ROLES } from './trace-helpers.ts';

interface RawAttr {
  key: string;
  value?: { stringValue?: string };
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

/** Match otel.decode.normalize_id for lookup only. Keep IDs in the original file untouched. */
function spanIndexKey(id: string): string {
  // An eight-byte span ID encodes to eleven Base64 characters and one padding character.
  if (/^[A-Za-z0-9+/]{11}=$/.test(id)) {
    const bytes = atob(id);
    if (bytes !== '\0'.repeat(8)) {
      return Array.from(bytes, c => c.charCodeAt(0).toString(16).padStart(2, '0')).join('');
    }
  }
  return id.trim().toLowerCase();
}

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
        if (typeof span.spanID === 'string') spanIndex.set(spanIndexKey(span.spanID), { raw: span });
      }
    }
    return { format: 'jaeger', fileName, rawData: whole, spanIndex };
  }

  if (whole !== undefined) {
    if (Array.isArray(whole)) {
      whole.forEach(span => indexOtlp(span, spanIndex));
    } else {
      indexOtlp(whole as RawOtlp, spanIndex);
    }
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
          if (typeof span.spanId === 'string') spanIndex.set(spanIndexKey(span.spanId), { raw: span });
        }
      }
    }
  } else if (typeof value.spanId === 'string') {
    spanIndex.set(spanIndexKey(value.spanId), { raw: value });
  }
}

const MESSAGE_KEYS = {
  user: ['gen_ai.input.messages', 'gen_ai.prompt', 'gen_ai.request.messages'],
  response: ['gen_ai.output.messages', 'gen_ai.completion', 'gen_ai.response.messages'],
};
const INDEXED_PREFIX = { user: 'gen_ai.prompt.', response: 'gen_ai.completion.' };

type Field = 'user' | 'response';

export function applyEditsAndSerialize(
  parsedFile: ParsedTraceFile,
  invocations: Invocation[],
  editMappings: SpanEditMapping[]
): string {
  const mappingByInvId = new Map(editMappings.map(m => [m.invocationId, m]));

  for (const inv of invocations) {
    const mapping = mappingByInvId.get(inv.invocationId);
    if (!mapping) continue;

    const userText = inv.userContent?.parts?.[0]?.text;
    const responseText = inv.finalResponse?.parts?.[0]?.text;

    if (userText !== undefined && mapping.userInputSpanId) {
      patchSpan(parsedFile, mapping.userInputSpanId, 'user', userText);
    }
    if (responseText !== undefined && mapping.finalResponseSpanId) {
      patchSpan(parsedFile, mapping.finalResponseSpanId, 'response', responseText);
    }
  }

  return serialize(parsedFile);
}

interface AttrStore {
  get(key: string): unknown;
  set(key: string, value: string): void;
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
    get: key => find(key)?.value?.stringValue,
    set: (key, value) => {
      for (const attrs of lists) {
        for (const attr of attrs) {
          if (attr.key === key && attr.value?.stringValue !== undefined) attr.value = { stringValue: value };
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
