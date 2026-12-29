import { useEffect, useState } from 'react';
import styled from '@emotion/styled';
import { getQueueItemSession } from '../../api/client';
import type { TurnView } from '../../lib/liveSessions';
import { TurnMessages } from '../streaming/LiveConversationPanel';

// region Styles
const Turns = styled.div`
  background: var(--bg-elevated);
  padding: 16px;
  border-radius: 8px;
`;

const Turn = styled.div`
  &:not(:last-child) {
    margin-bottom: 20px;
    padding-bottom: 20px;
    border-bottom: 1px solid var(--border-subtle);
  }
`;

const TurnTitle = styled.div`
  font-size: 11px;
  font-weight: 700;
  color: #7C3AED;
  margin-bottom: 12px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
`;

const Notice = styled.div`
  color: var(--text-tertiary);
  font-size: 13px;
`;

// region Component
interface SavedConversationProps {
  queueId: string;
  itemId: string;
}

/** The turns of a queued session's saved copy. Give it a ``key`` of the item id. */
export function SavedConversation({ queueId, itemId }: SavedConversationProps) {
  const [turns, setTurns] = useState<TurnView[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    getQueueItemSession(queueId, itemId)
      .then((session) => active && setTurns(session.turns))
      .catch((e) => active && setError(e instanceof Error ? e.message : 'Failed to load the conversation'));
    return () => { active = false; };
  }, [queueId, itemId]);

  if (error) return <Notice role="alert">{error}</Notice>;
  if (!turns) return <Notice>Loading conversation...</Notice>;
  if (turns.length === 0) return <Notice>No conversation data available.</Notice>;

  return (
    <Turns>
      {turns.map((turn, idx) => (
        <Turn key={`${turn.traceId}:${turn.spanId}`}>
          <TurnTitle>Turn {idx + 1}</TurnTitle>
          <TurnMessages turn={turn} />
        </Turn>
      ))}
    </Turns>
  );
}
