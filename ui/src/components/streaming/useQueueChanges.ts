import { useEffect, useMemo, useRef, useState } from 'react';
import { queueChanges } from '../../api/client';
import { isComplete, primaryTraceId, sessionId, type Session } from '../../lib/liveSessions';
import type { AnnotationQueue } from '../../lib/types';

type Check = { session: Session; queues: AnnotationQueue[]; updated?: string[] };

export function useQueueChanges(sessions: Map<string, Session>, queues: AnnotationQueue[]) {
  const memberships = useMemo(() => {
    const byTrace = new Map<string, AnnotationQueue[]>();
    for (const queue of queues) {
      for (const id of queue.primaryTraceIds) {
        const list = byTrace.get(id) ?? [];
        list.push(queue);
        byTrace.set(id, list);
      }
    }
    return byTrace;
  }, [queues]);

  const [checks, setChecks] = useState(new Map<string, Check>());
  const requested = useRef(new Map<string, Session>());
  const controller = useRef(new AbortController());
  useEffect(() => {
    const current = new AbortController();
    controller.current = current;
    requested.current.clear();
    return () => current.abort();
  }, [memberships]);

  // Drop references to old conversations even when there is nothing left to compare.
  const obsolete = [...checks].filter(([id, check]) => check.queues !== queues || sessions.get(id) !== check.session);
  if (obsolete.length) {
    const next = new Map(checks);
    for (const [id] of obsolete) next.delete(id);
    setChecks(next);
  }

  useEffect(() => {
    const { signal } = controller.current;
    const batch: Session[] = [];
    for (const [id, session] of requested.current) {
      if (sessions.get(id) !== session) requested.current.delete(id);
    }
    for (const [id, session] of sessions) {
      if (!isComplete(session) || !memberships.has(primaryTraceId(session))) continue;
      if (requested.current.get(id) === session) continue;
      requested.current.set(id, session);
      batch.push(session);
    }
    if (!batch.length) return;
    // Let the initial queue refresh and stream snapshot settle before starting a request.
    setTimeout(() => {
      if (signal.aborted) return;
      const ready = batch.filter(s => requested.current.get(sessionId(s)) === s);
      // A new Live frame replaces the session object. Ignore late responses for previous frames.
      for (let i = 0; i < ready.length; i += 100) {
        const group = ready.slice(i, i + 100);
        const request = Object.fromEntries(group.map(s => [sessionId(s), primaryTraceId(s)]));
        void queueChanges(request, signal).catch(() => undefined).then(result => {
          if (signal.aborted) return;
          const current = group.filter(s => requested.current.get(sessionId(s)) === s);
          setChecks(prev => {
            const next = new Map(prev);
            for (const session of current) {
              next.set(sessionId(session), { session, queues, updated: result?.[primaryTraceId(session)] });
            }
            return next;
          });
        });
      }
    }, 30);
  }, [memberships, sessions, queues]);

  return (session: Session) => {
    const check = checks.get(sessionId(session));
    const checked = check?.session === session && check.queues === queues;
    return (memberships.get(primaryTraceId(session)) ?? []).map(queue => ({
      queue,
      status: checked && !check.updated ? 'Comparison unavailable'
        : checked && check.updated?.includes(queue.queueId) ? 'Updated since queued' : '',
    }));
  };
}
