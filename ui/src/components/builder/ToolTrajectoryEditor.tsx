import React, { useState } from 'react';
import { css } from '@emotion/react';
import { Input, Tag } from 'antd';
import type { JsonObject } from '@bufbuild/protobuf';
import type { IntermediateData, ToolCall, ToolResponse } from '../../lib/types';
import { pairToolResponses } from '../../lib/toolPairing';

interface Props {
  data: IntermediateData;
  onChange: (data: IntermediateData) => void;
  onValidityChange: (valid: boolean) => void;
}

export const ToolTrajectoryEditor: React.FC<Props> = ({ data, onChange, onValidityChange }) => {
  const [invalid, setInvalid] = useState<Set<number>>(new Set());
  const responses = pairToolResponses(data.toolUses, data.toolResponses);
  return <div>
    {data.toolUses.map((call, index) => <ToolFields
      key={call.id || index}
      call={call}
      response={responses[index]}
      onValidityChange={valid => {
        const next = new Set(invalid);
        if (valid) next.delete(index); else next.add(index);
        setInvalid(next);
        onValidityChange(next.size === 0);
      }}
      onChange={(updated, response) => {
        const toolUses = data.toolUses.map((value, i) => i === index ? updated : value);
        const toolResponses = data.toolResponses.map(value =>
          value === responses[index] && response ? response : value);
        onChange({ ...data, toolUses, toolResponses });
      }}
    />)}
  </div>;
};

function ToolFields({ call, response, onChange, onValidityChange }: {
  call: ToolCall;
  response?: ToolResponse;
  onChange: (call: ToolCall, response?: ToolResponse) => void;
  onValidityChange: (valid: boolean) => void;
}) {
  const [draft, setDraft] = useState({
    name: call.name,
    args: JSON.stringify(call.args, null, 2),
    response: JSON.stringify(response?.response || {}, null, 2),
  });
  const [errors, setErrors] = useState<Record<string, string>>({});
  const change = (field: keyof typeof draft, text: string) => {
    const next = { ...draft, [field]: text };
    setDraft(next);
    const nextErrors: Record<string, string> = {};
    const objects: Record<string, JsonObject> = {};
    if (!next.name.trim()) nextErrors.name = 'Enter a tool name.';
    for (const key of response ? ['args', 'response'] as const : ['args'] as const) {
      try {
        const value = JSON.parse(next[key]);
        if (value === null || typeof value !== 'object' || Array.isArray(value)) {
          nextErrors[key] = 'Enter a JSON object.';
        } else objects[key] = value;
      } catch { nextErrors[key] = 'Enter valid JSON.'; }
    }
    setErrors(nextErrors);
    const valid = Object.keys(nextErrors).length === 0;
    onValidityChange(valid);
    if (valid) onChange(
      { ...call, name: next.name, args: objects.args },
      response && { ...response, name: next.name, response: objects.response },
    );
  };
  return <div css={toolStyle}>
    <Tag>Tool call{call.id ? ': ' + call.id : ''}</Tag>
    <label>
      Tool name
      <Input aria-label="Tool name" value={draft.name} status={errors.name ? 'error' : undefined}
        onChange={event => change('name', event.target.value)} />
    </label>
    {errors.name && <div role="alert">{errors.name}</div>}
    <label>
      Arguments (JSON)
      <Input.TextArea aria-label="Tool arguments" value={draft.args} autoSize={{ minRows: 2, maxRows: 12 }}
        status={errors.args ? 'error' : undefined} onChange={event => change('args', event.target.value)} />
    </label>
    {errors.args && <div role="alert">{errors.args}</div>}
    {response ? <label>
      Result (JSON)
      <Input.TextArea aria-label="Tool result" value={draft.response} autoSize={{ minRows: 2, maxRows: 12 }}
        status={errors.response ? 'error' : undefined} onChange={event => change('response', event.target.value)} />
    </label> : <div>No recorded result.</div>}
    {errors.response && <div role="alert">{errors.response}</div>}
  </div>;
}

const toolStyle = css`
  border: 1px solid var(--border-default);
  border-radius: 4px;
  padding: 12px;
  margin-bottom: 8px;
  label { display: block; margin-top: 12px; font-size: 0.8rem; }
  textarea { font-family: monospace; }
  [role="alert"] { color: var(--status-failure); font-size: 0.75rem; margin-top: 4px; }
`;
