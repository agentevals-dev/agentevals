import { useEffect, useRef, useState } from 'react';
import type { AnnotationQueueItem } from '../../lib/types';
import { listQueueItems } from '../../api/client';

interface LoadedItems {
  queueId: string;
  items: AnnotationQueueItem[];
  error?: string;
}

export const errorText = (error: unknown) => (error instanceof Error ? error.message : 'Unknown error');

/** The items of one queue, reloaded when `membership` changes. Local edits win over an older load. */
export function useQueueItems(queueId: string | undefined, membership: string | undefined) {
  const [loaded, setLoaded] = useState<LoadedItems | null>(null);
  const [reloads, setReloads] = useState(0);
  const writes = useRef(0);

  useEffect(() => {
    if (!queueId) return;
    let active = true;
    const writesBefore = writes.current;
    listQueueItems(queueId)
      .then((items) => {
        if (!active) return;
        // A save or removal after this request started is newer than its answer: ask again.
        if (writes.current !== writesBefore) setReloads((n) => n + 1);
        else setLoaded({ queueId, items });
      })
      // Keep the items already shown, so an open editor and its draft survive a failed reload.
      .catch((error) => active && setLoaded((prev) => ({
        queueId, items: prev?.queueId === queueId ? prev.items : [], error: errorText(error),
      })));
    return () => { active = false; };
    // A session added elsewhere changes the queue's membership but not its id.
  }, [queueId, reloads, membership]);

  const update = (inQueue: string, change: (items: AnnotationQueueItem[]) => AnnotationQueueItem[]) => {
    writes.current++;
    setLoaded(prev => (prev?.queueId === inQueue ? { ...prev, items: change(prev.items) } : prev));
  };

  return {
    current: loaded && loaded.queueId === queueId ? loaded : null,
    reload: () => setReloads((n) => n + 1),
    replaceItem: (inQueue: string, updated: AnnotationQueueItem) =>
      update(inQueue, items => items.map(item => (item.itemId === updated.itemId ? updated : item))),
    removeItem: (inQueue: string, itemId: string) =>
      update(inQueue, items => items.filter(item => item.itemId !== itemId)),
  };
}
