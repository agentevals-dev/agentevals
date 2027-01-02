import React, { useState } from 'react';
import { Popconfirm, Table } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { css } from '@emotion/react';
import { Clock, User, Cpu, MessageSquare, ChevronRight, ChevronDown, Trash2 } from 'lucide-react';
import type { AnnotationQueueItem } from '../../lib/types';
import { startedAtIso, totalTokens } from '../../lib/liveSessions';
import { SavedConversation } from './SavedConversation';

interface AnnotationTableProps {
  queueId: string;
  items: AnnotationQueueItem[];
  onSelectItem: (itemId: string) => void;
  selectedGoldenId: string | null;
  selectedIds: string[];
  onSelectSessions: (ids: string[]) => void;
  onSelectGolden: (itemId: string) => void;
  onRemoveItem: (itemId: string) => Promise<void>;
}

const tableStyle = css`
  width: 100%;

  .ant-table {
    background: var(--bg-surface);
    border: 1px solid var(--border-default);
    border-radius: 8px;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
  }

  .ant-table-container {
    width: 100%;
  }

  .ant-table-content {
    overflow-x: auto;
  }

  .ant-table-thead > tr > th {
    background: var(--bg-elevated);
    color: var(--text-primary);
    font-weight: 600;
    border-bottom: 2px solid var(--border-default);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    padding: 12px 16px;
  }

  .ant-table-tbody > tr {
    cursor: pointer;
    transition: all 0.2s ease;
    border-bottom: 1px solid var(--border-subtle);
    border-left: 4px solid transparent;
    background: transparent !important;
    outline: 2px solid transparent;
    outline-offset: -2px;

    &:hover {
      border-left-color: var(--accent-primary);
      outline-color: var(--accent-primary);
      background: transparent !important;
    }
  }

  .ant-table-tbody > tr > td {
    padding: 12px 16px;
    color: var(--text-primary);
    background: transparent !important;
  }

  .ant-table-tbody > tr:hover > td {
    background: transparent !important;
  }

  .ant-table-thead > tr > th,
  .ant-table-tbody > tr > td {
    border-color: var(--border-default);
  }

  .ant-table-tbody > tr:last-child > td {
    border-bottom: none;
  }

  .cell-with-icon {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .preview-text {
    font-size: 12px;
    color: var(--text-secondary);
    max-width: 200px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .ant-table-expanded-row > td {
    padding: 16px !important;
    background: var(--bg-surface) !important;
  }

  .ant-table-expanded-row:hover > td {
    background: var(--bg-surface) !important;
  }
`;

const turnCount = (item: AnnotationQueueItem) => item.summary.totals?.turns ?? 0;

export const AnnotationTable: React.FC<AnnotationTableProps> = ({
  queueId,
  items,
  onSelectItem,
  selectedGoldenId,
  selectedIds,
  onSelectSessions,
  onSelectGolden,
  onRemoveItem,
}) => {
  const [expandedRowKeys, setExpandedRowKeys] = useState<string[]>([]);

  const columns: ColumnsType<AnnotationQueueItem> = [
    {
      title: 'Start Time',
      key: 'startTime',
      width: 180,
      render: (_: unknown, { summary }: AnnotationQueueItem) => {
        const startTime = startedAtIso(summary);
        if (!startTime) return <span style={{ color: 'var(--text-tertiary)', fontSize: 12 }}>—</span>;
        return (
          <div className="cell-with-icon">
            <Clock size={14} />
            <span style={{ fontSize: 12 }}>{new Date(startTime).toLocaleString('en-US', {
              month: 'short', day: 'numeric',
              hour: '2-digit', minute: '2-digit', second: '2-digit',
            })}</span>
          </div>
        );
      },
    },
    {
      title: 'Agent Name',
      key: 'agentName',
      width: 150,
      render: (_: unknown, { summary }: AnnotationQueueItem) => (
        <div className="cell-with-icon">
          <User size={14} />
          <span style={{ fontSize: 13 }}>{summary.agent || '—'}</span>
        </div>
      ),
    },
    {
      title: 'Session ID',
      dataIndex: 'sessionId',
      key: 'sessionId',
      width: 140,
      render: (sessionId: string) => (
        <span style={{ fontFamily: 'monospace', fontSize: 12, color: 'var(--text-primary)', fontWeight: 500 }}>
          {sessionId}
        </span>
      ),
    },
    {
      title: 'Conversation',
      key: 'conversation',
      width: 280,
      render: (_: unknown, record: AnnotationQueueItem) => {
        const numTurns = turnCount(record);
        const isExpanded = expandedRowKeys.includes(record.itemId);
        const firstUserInput = record.summary.firstUserText ?? '';

        if (numTurns > 1) {
          return (
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              <span
                onClick={(e) => {
                  e.stopPropagation();
                  setExpandedRowKeys(isExpanded
                    ? expandedRowKeys.filter(k => k !== record.itemId)
                    : [...expandedRowKeys, record.itemId]);
                }}
                style={{ cursor: 'pointer', display: 'flex', alignItems: 'center' }}
              >
                {isExpanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
              </span>
              <MessageSquare size={14} />
              <span style={{ fontWeight: 600, fontSize: 12 }}>{numTurns} turns</span>
            </div>
          );
        }

        return (
          <div className="cell-with-icon">
            <MessageSquare size={14} />
            <span className="preview-text">{firstUserInput || '—'}</span>
          </div>
        );
      },
    },
    {
      title: 'Model',
      key: 'model',
      width: 150,
      render: (_: unknown, { summary }: AnnotationQueueItem) => (
        <div className="cell-with-icon">
          <Cpu size={14} />
          <span style={{ fontSize: 12 }}>{summary.models[0] || '—'}</span>
        </div>
      ),
    },
    {
      title: 'Tokens',
      key: 'totalTokens',
      width: 100,
      render: (_: unknown, { summary }: AnnotationQueueItem) => {
        const tokens = totalTokens(summary.totals?.usage);
        return (
          <span style={{ fontSize: 12, color: tokens ? '#10b981' : 'var(--text-tertiary)' }}>
            {tokens ? tokens.toLocaleString() : '—'}
          </span>
        );
      },
    },
    {
      title: 'Annotated',
      key: 'annotated',
      width: 110,
      render: (_: unknown, record: AnnotationQueueItem) => {
        if (!record.annotation) {
          return (
            <span style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>—</span>
          );
        }
        return (
          <span style={{ fontSize: '18px', lineHeight: 1 }}>
            {record.annotation.label === 'looks_correct' ? '👍' : '👎'}
          </span>
        );
      },
    },
    {
      title: 'EvalSet',
      key: 'evalset',
      width: 130,
      render: (_: unknown, record: AnnotationQueueItem) => {
        const isGolden = selectedGoldenId === record.itemId;
        if (turnCount(record) === 0) return <span style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>—</span>;
        return (
          <button
            onClick={(e) => {
              e.stopPropagation();
              onSelectGolden(record.itemId);
            }}
            style={{
              padding: '5px 12px',
              borderRadius: '6px',
              fontSize: '12px',
              fontWeight: 600,
              background: isGolden ? '#7C3AED' : 'transparent',
              border: isGolden ? 'none' : '1.5px solid var(--border)',
              color: isGolden ? 'white' : 'var(--text-primary)',
              cursor: 'pointer',
              transition: 'all 0.2s',
              whiteSpace: 'nowrap',
            }}
          >
            {isGolden ? 'EvalSet ✓' : 'Set as EvalSet'}
          </button>
        );
      },
    },
    {
      title: '',
      key: 'remove',
      width: 56,
      render: (_: unknown, record: AnnotationQueueItem) => (
        <span onClick={(e) => e.stopPropagation()}>
          <Popconfirm
            title="Remove this session from the queue?"
            description="This deletes its saved copy and its annotation for everyone."
            okText="Remove"
            okButtonProps={{ danger: true }}
            onConfirm={() => onRemoveItem(record.itemId)}
          >
            <button
              aria-label={`Remove ${record.sessionId}`}
              style={{ background: 'transparent', border: 'none', color: 'var(--text-tertiary)', cursor: 'pointer', padding: '4px' }}
            >
              <Trash2 size={14} />
            </button>
          </Popconfirm>
        </span>
      ),
    },
  ];

  const expandedRowRender = (record: AnnotationQueueItem) => (
    <div style={{ marginLeft: '40px' }}>
      <SavedConversation queueId={queueId} itemId={record.itemId} />
    </div>
  );

  return (
    <div css={tableStyle}>
      <Table
        columns={columns}
        dataSource={items}
        rowKey="itemId"
        rowSelection={selectedGoldenId ? {
          columnTitle: checkbox => <span>Evaluate {checkbox}</span>,
          columnWidth: 110,
          renderCell: (_, item, __, checkbox) => item.itemId === selectedGoldenId ? '—' : checkbox,
          selectedRowKeys: selectedIds,
          getTitleCheckboxProps: () => ({ 'aria-label': 'Select all sessions to evaluate' }),
          getCheckboxProps: item => ({
            disabled: item.itemId === selectedGoldenId || turnCount(item) === 0,
            'aria-label': `Evaluate ${item.sessionId}`,
          }),
          onChange: keys => onSelectSessions(keys.map(String)),
        } : undefined}
        pagination={false}
        scroll={{ x: 'max-content' }}
        expandable={{
          expandedRowKeys,
          onExpand: (expanded, record) => {
            setExpandedRowKeys(expanded
              ? [...expandedRowKeys, record.itemId]
              : expandedRowKeys.filter(k => k !== record.itemId));
          },
          expandedRowRender,
          rowExpandable: (record) => turnCount(record) > 1,
          expandIcon: () => null,
        }}
        onRow={(record) => ({
          onClick: () => onSelectItem(record.itemId),
        })}
      />
    </div>
  );
};
