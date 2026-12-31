import assert from 'node:assert/strict';
import test from 'node:test';
import { applyEditsAndSerialize, parseTraceFileForEditing } from '../src/lib/trace-patcher.ts';

const parent = '0123456789abcdef';
const child = 'abcdef1234567890';

for (const [encoding, rawId] of [
  ['uppercase hex', child.toUpperCase()],
  ['Base64', Buffer.from(child, 'hex').toString('base64')],
]) {
  test(`edits a child with a ${encoding} ID using the backend's lowercase span ID`, () => {
    const spans = [
      { spanId: parent },
      {
        spanId: rawId,
        parentSpanId: parent,
        attributes: [
          { key: 'gen_ai.input.messages', value: { stringValue: '[{"role":"user","content":"hello"}]' } },
          { key: 'gen_ai.output.messages', value: { stringValue: '[{"role":"assistant","content":"hi"}]' } },
        ],
      },
    ];
    const raw = JSON.stringify({ resourceSpans: [{ scopeSpans: [{ spans }] }] });
    const file = parseTraceFileForEditing(raw, 'trace.json');
    const saved = applyEditsAndSerialize(file, [{
      invocationId: parent,
      userContent: { parts: [{ text: 'question' }] },
      finalResponse: { parts: [{ text: 'answer' }] },
    }], [{ invocationId: parent, userInputSpanId: child, finalResponseSpanId: child }]);

    assert.equal(saved, raw.replace('hello', 'question').replace('hi', 'answer'));
  });
}
