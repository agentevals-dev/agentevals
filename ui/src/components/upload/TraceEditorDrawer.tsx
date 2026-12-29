import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { css } from '@emotion/react';
import { Drawer, Button, Modal, message, Alert } from 'antd';
import { Save } from 'lucide-react';
import { useTraceContext } from '../../context/TraceContext';
import { InvocationEditor } from '../builder/InvocationEditor';
import { RawJsonPreview } from './RawJsonPreview';
import { readFileAsText } from '../../lib/utils';
import { loadTraces } from '../../lib/trace-loader';
import { convertTraces } from '../../api/client';
import { parseTraceFileForEditing, buildEditMappings, applyEditsAndSerialize } from '../../lib/trace-patcher';
import type { Invocation, ParsedTraceFile, SpanEditMapping } from '../../lib/types';

interface TraceEditorDrawerProps {
  file: File;
  fileIndex: number;
  open: boolean;
  onClose: () => void;
}

interface TraceGroup {
  traceId: string;
  invocations: Invocation[];
}

export const TraceEditorDrawer: React.FC<TraceEditorDrawerProps> = ({ file, fileIndex, open, onClose }) => {
  const { state, actions } = useTraceContext();
  const [traceGroups, setTraceGroups] = useState<TraceGroup[]>([]);
  const [parsedFile, setParsedFile] = useState<ParsedTraceFile | null>(null);
  const [editMappings, setEditMappings] = useState<SpanEditMapping[]>([]);
  const [loading, setLoading] = useState(true);
  const [dirty, setDirty] = useState(false);
  const [originalInvocations, setOriginalInvocations] = useState<Invocation[]>([]);
  const [invalidTools, setInvalidTools] = useState<Set<string>>(new Set());
  const [error, setError] = useState<string | null>(null);

  // Opening the drawer, or another file, starts over (state adjusted during render, not in an effect).
  const [shown, setShown] = useState({ open, file });
  if (shown.open !== open || shown.file !== file) {
    setShown({ open, file });
    if (open) {
      setLoading(true);
      setError(null);
      setDirty(false);
      setInvalidTools(new Set());
    }
  }

  useEffect(() => {
    if (!open) return;

    Promise.all([
      readFileAsText(file).then(async content => ({
        parsed: parseTraceFileForEditing(content, file.name),
        traces: await loadTraces(content),
      })),
      convertTraces([file]),
    ])
      .then(([{ parsed, traces }, response]) => {
        const groups = response.traces
          .filter(t => t.invocations.length > 0)
          .map(t => ({ traceId: t.traceId, invocations: t.invocations }));
        const originals = groups.flatMap(group => group.invocations);
        setParsedFile(parsed);
        setOriginalInvocations(originals);
        setEditMappings(buildEditMappings(traces, originals.map(inv => inv.invocationId)));
        setTraceGroups(groups);
        setLoading(false);
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : 'Failed to parse trace file');
        setLoading(false);
      });
  }, [file, open]);

  const handleClose = useCallback(() => {
    if (dirty) {
      Modal.confirm({
        title: 'Discard changes?',
        content: 'You have unsaved changes that will be lost.',
        okText: 'Discard',
        okType: 'danger',
        onOk: onClose,
      });
    } else {
      onClose();
    }
  }, [dirty, onClose]);

  const handleApply = useCallback(() => {
    if (!parsedFile) return;

    const allInvocations = traceGroups.flatMap(g => g.invocations);
    const content = applyEditsAndSerialize(parsedFile, allInvocations, editMappings, originalInvocations);
    const newFile = new File([content], file.name, { type: 'application/octet-stream' });

    const newFiles = [...state.traceFiles];
    newFiles[fileIndex] = newFile;
    actions.setTraceFiles(newFiles);

    setDirty(false);
    message.success('Trace file updated');
    onClose();
  }, [parsedFile, traceGroups, editMappings, originalInvocations, file.name, fileIndex, state.traceFiles, actions, onClose]);

  const handleInvocationChange = useCallback((traceIdx: number, invIdx: number, updated: Invocation) => {
    setTraceGroups(prev => {
      const newGroups = [...prev];
      const group = { ...newGroups[traceIdx] };
      const invs = [...group.invocations];
      invs[invIdx] = updated;
      group.invocations = invs;
      newGroups[traceIdx] = group;
      return newGroups;
    });
    setDirty(true);
  }, []);

  const preview = useMemo(() => {
    if (!parsedFile || !dirty || invalidTools.size) return { content: null, error: null };
    try {
      return {
        content: applyEditsAndSerialize(parsedFile, traceGroups.flatMap(g => g.invocations), editMappings, originalInvocations),
        error: null,
      };
    } catch (err) {
      return { content: null, error: err instanceof Error ? err.message : 'Cannot save tool edits.' };
    }
  }, [parsedFile, traceGroups, editMappings, originalInvocations, dirty, invalidTools]);

  const initialContent = useMemo(() => {
    if (!parsedFile) return '';
    if (parsedFile.format === 'otlp-jsonl') {
      return (parsedFile.rawData as unknown[]).map(line => JSON.stringify(line)).join('\n');
    }
    return JSON.stringify(parsedFile.rawData, null, 2);
  }, [parsedFile]);

  const totalInvocations = traceGroups.reduce((sum, g) => sum + g.invocations.length, 0);

  return (
    <Drawer
      title={null}
      placement="right"
      width="85%"
      open={open}
      onClose={handleClose}
      destroyOnClose
      closable={false}
      styles={{
        header: { display: 'none' },
        body: { padding: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden', background: 'var(--bg-primary)' },
      }}
    >
      <div css={headerStyle}>
        <div css={leftSectionStyle}>
          <div css={titleStyle}>
            <h1>Edit Trace</h1>
            <span css={subtitleStyle}>{file.name}</span>
          </div>
          {dirty && <span css={unsavedBadgeStyle}>unsaved changes</span>}
        </div>
        <div css={rightSectionStyle}>
          <Button css={cancelButtonStyle} onClick={handleClose}>
            Cancel
          </Button>
          <Button css={applyButtonStyle} type="primary" icon={<Save size={16} />} onClick={handleApply} disabled={!dirty || !parsedFile || invalidTools.size > 0 || !!preview.error}>
            Apply Changes
          </Button>
        </div>
      </div>

      {loading && (
        <div css={centeredMessageStyle}>Loading trace data...</div>
      )}

      {error && (
        <div css={css`${centeredMessageStyle}; color: var(--status-failure);`}>{error}</div>
      )}

      {preview.error && <Alert type="error" showIcon message={preview.error} />}
      {!loading && !error && (
        <div css={contentStyle}>
          <div css={editorPanelStyle}>
            {totalInvocations === 0 ? (
              <div css={emptyMessageStyle}>
                No invocations could be extracted from this trace file.
              </div>
            ) : (
              traceGroups.map((group, gIdx) => (
                <div key={group.traceId} style={{ marginBottom: gIdx < traceGroups.length - 1 ? 24 : 0 }}>
                  {traceGroups.length > 1 && (
                    <div css={traceIdBadgeStyle}>
                      Trace: {group.traceId.substring(0, 16)}...
                      <span css={traceIdCountStyle}>
                        ({group.invocations.length} invocation{group.invocations.length !== 1 ? 's' : ''})
                      </span>
                    </div>
                  )}
                  <div css={sectionLabelStyle}>
                    Invocations ({group.invocations.length})
                  </div>
                  {group.invocations.map((inv, iIdx) => (
                    <InvocationEditor
                      key={inv.invocationId}
                      invocation={inv}
                      onChange={(updated) => handleInvocationChange(gIdx, iIdx, updated)}
                      onToolsValidityChange={valid => {
                        setInvalidTools(prev => {
                          const next = new Set(prev);
                          if (valid) next.delete(inv.invocationId); else next.add(inv.invocationId);
                          return next;
                        });
                      }}
                    />
                  ))}
                </div>
              ))
            )}
          </div>
          <div css={previewPanelStyle}>
            <RawJsonPreview
              content={preview.content || initialContent}
              title="Trace File Preview"
            />
          </div>
        </div>
      )}
    </Drawer>
  );
};

const headerStyle = css`
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 16px 24px;
  border-bottom: 1px solid var(--border-default);
  background: var(--bg-surface);
  flex-shrink: 0;
`;

const leftSectionStyle = css`
  display: flex;
  align-items: center;
  gap: 16px;
`;

const titleStyle = css`
  display: flex;
  flex-direction: column;
  gap: 4px;

  h1 {
    margin: 0;
    font-size: 1.25rem;
    font-weight: 600;
    color: var(--text-primary);
  }
`;

const subtitleStyle = css`
  font-size: 0.75rem;
  color: var(--text-secondary);
  font-family: monospace;
`;

const unsavedBadgeStyle = css`
  font-size: 0.7rem;
  color: var(--status-warning);
  font-weight: 500;
  padding: 2px 8px;
  border-radius: 4px;
  background: rgba(245, 158, 11, 0.1);
`;

const rightSectionStyle = css`
  display: flex;
  gap: 12px;
`;

const cancelButtonStyle = css`
  &.ant-btn {
    background: transparent;
    border-color: var(--border-default);
    color: var(--text-secondary);

    &:hover {
      border-color: var(--text-secondary);
      color: var(--text-primary);
      background: rgba(255, 255, 255, 0.04);
    }
  }
`;

const applyButtonStyle = css`
  &.ant-btn-primary {
    background-color: var(--accent-primary);
    border-color: var(--accent-primary);

    &:hover {
      background-color: var(--accent-primary);
      border-color: var(--accent-primary);
      opacity: 0.85;
    }

    &:disabled {
      background-color: rgba(168, 85, 247, 0.3);
      border-color: transparent;
      color: rgba(255, 255, 255, 0.4);
    }
  }
`;

const contentStyle = css`
  flex: 1;
  display: flex;
  flex-direction: row;
  overflow: hidden;
`;

const editorPanelStyle = css`
  width: 50%;
  flex-shrink: 0;
  overflow-y: auto;
  padding: 24px;
`;

const previewPanelStyle = css`
  width: 50%;
  flex-shrink: 0;
  border-left: 1px solid var(--border-default);
  background: var(--bg-surface);
  overflow-y: auto;
`;

const centeredMessageStyle = css`
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 1;
  padding: 48px;
  color: var(--text-secondary);
  font-size: 0.875rem;
`;

const emptyMessageStyle = css`
  text-align: center;
  padding: 40px;
  color: var(--text-secondary);
  font-size: 0.875rem;
`;

const traceIdBadgeStyle = css`
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 12px;
  padding: 6px 10px;
  background: var(--bg-surface);
  border-radius: 6px;
  border: 1px solid var(--border-default);
  font-family: monospace;
`;

const traceIdCountStyle = css`
  font-weight: 400;
  margin-left: 8px;
`;

const sectionLabelStyle = css`
  font-size: 0.85rem;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 12px;
`;
