import { useCallback, useEffect, useRef, useState } from 'react';
import { message, Popconfirm, Select } from 'antd';
import { useTraceContext } from '../../context/TraceContext';
import { AnnotationTable } from './AnnotationTable';
import { AnnotationDetailPanel } from './AnnotationDetailPanel';
import type { Annotation, AnnotationQueue, AnnotationQueueItem } from '../../lib/types';
import {
  AnnotationConflictError,
  annotateQueueItem,
  createAnnotationQueue,
  createQueueItemEvalSet,
  deleteAnnotationQueue,
  deleteQueueItem,
  getQueueItemTrace,
  listQueueItems,
} from '../../api/client';

const retryButtonStyle = {
  padding: '6px 14px', borderRadius: '8px', background: 'transparent',
  border: '1.5px solid var(--border)', color: 'var(--text-primary)',
  fontSize: '13px', fontWeight: 600, cursor: 'pointer',
} as const;

// The server accepts at most 1,000 files in one upload, and the golden eval set is one of them.
const MAX_EVALUATED_SESSIONS = 999;

const errorText = (error: unknown) => (error instanceof Error ? error.message : 'Unknown error');

export function AnnotationQueueView() {
  const { state, actions } = useTraceContext();
  const { annotationQueues, currentAnnotationQueueId } = state;
  const { refreshAnnotationQueues } = actions;

  const [loaded, setLoaded] = useState<{ queueId: string; items: AnnotationQueueItem[]; error?: string } | null>(null);
  // The item as it was when opened, so its editor and draft outlive a refresh that drops it.
  const [openedItem, setOpenedItem] = useState<AnnotationQueueItem | null>(null);
  const writes = useRef(0);
  const [selectedGoldenId, setSelectedGoldenId] = useState<string | null>(null);
  const [isPreparingEvaluation, setIsPreparingEvaluation] = useState(false);
  const [newQueueName, setNewQueueName] = useState('');
  const [showNewQueueInput, setShowNewQueueInput] = useState(false);

  const currentQueue = annotationQueues.find(q => q.queueId === currentAnnotationQueueId)
    || annotationQueues[0]
    || null;
  const queueId = currentQueue?.queueId;
  const membership = currentQueue?.sessionIds.join('\n');
  const current = loaded && loaded.queueId === queueId ? loaded : null;
  const items = current?.items ?? [];
  const listedItem = items.find(item => item.itemId === openedItem?.itemId) ?? null;
  const selectedItem = listedItem ?? openedItem;
  // The draft stays with its own queue, also when that queue was deleted and another one shows.
  const selectedRemoved = !!openedItem
    && (openedItem.queueId !== queueId || (!listedItem && !!current && !current.error));
  const goldenItem = items.find(item => item.itemId === selectedGoldenId) ?? null;

  const [queuesLoaded, setQueuesLoaded] = useState(false);
  const [queuesError, setQueuesError] = useState<string | null>(null);
  const [itemsReload, setItemsReload] = useState(0);
  const [isCreating, setIsCreating] = useState(false);
  const queueIdRef = useRef(queueId);
  useEffect(() => { queueIdRef.current = queueId; }, [queueId]);

  const onQueuesLoaded = () => {
    setQueuesLoaded(true);
    setQueuesError(null);
  };
  const onQueuesFailed = (error: unknown) => {
    setQueuesError(`Failed to load queues: ${errorText(error)}`);
    message.error(`Failed to load queues: ${errorText(error)}`);
  };
  const reloadQueues = () => refreshAnnotationQueues().then(onQueuesLoaded, onQueuesFailed);

  // After a failed change, show what the server holds now: someone else may have deleted it.
  const resync = async () => {
    await reloadQueues();
    setItemsReload((n) => n + 1);
  };

  useEffect(() => {
    refreshAnnotationQueues().then(onQueuesLoaded, onQueuesFailed);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!queueId) return;
    let active = true;
    const writesBefore = writes.current;
    listQueueItems(queueId)
      .then((loadedItems) => {
        if (!active) return;
        // A save or removal after this request started is newer than its answer: ask again.
        if (writes.current !== writesBefore) setItemsReload((n) => n + 1);
        else setLoaded({ queueId, items: loadedItems });
      })
      // Keep the items already shown, so an open editor and its draft survive a failed reload.
      .catch((error) => active && setLoaded((prev) => ({
        queueId, items: prev?.queueId === queueId ? prev.items : [], error: errorText(error),
      })));
    return () => { active = false; };
    // A session added elsewhere changes the queue's membership but not its id.
  }, [queueId, itemsReload, membership]);

  const dirtyRef = useRef(false);
  const setDirty = useCallback((dirty: boolean) => { dirtyRef.current = dirty; }, []);
  const confirmDiscard = () => !dirtyRef.current || window.confirm('Discard the unsaved annotation?');

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    actions.setLeaveGuard(() => {
      if (!confirmDiscard()) return false;
      dirtyRef.current = false;
      return true;
    });
    return () => {
      mountedRef.current = false;
      actions.setLeaveGuard(null);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const closeItem = () => {
    if (!confirmDiscard()) return;
    dirtyRef.current = false;
    setOpenedItem(null);
    // A failed save left the list as it was, so the draft stayed open. Show the server's list now.
    void resync();
  };

  // Bumped when the queue or golden item changes, so a pending preparation for the old one stops.
  const preparation = useRef(0);

  const selectQueue = (id: string | null) => {
    preparation.current++;
    actions.setCurrentAnnotationQueueId(id);
    setOpenedItem(null);
    setSelectedGoldenId(null);
  };

  // Returns the item the editor now builds on: the saved one, or the newer one after a conflict.
  const handleSaveAnnotation = async (
    queueId: string,
    itemId: string,
    annotation: Pick<Annotation, 'label' | 'comment'>,
    replaces: string | null,
  ): Promise<{ saved: boolean; current?: AnnotationQueueItem }> => {
    const replaceItem = (updated: AnnotationQueueItem) => {
      writes.current++;
      setLoaded(prev => prev?.queueId === queueId
        ? { ...prev, items: prev.items.map(item => (item.itemId === itemId ? updated : item)) }
        : prev);
    };
    try {
      const updated = await annotateQueueItem(queueId, itemId, annotation, replaces);
      replaceItem(updated);
      return { saved: true, current: updated };
    } catch (error) {
      if (error instanceof AnnotationConflictError) {
        // The editor keeps the draft; the next save replaces the newer annotation on purpose.
        replaceItem(error.item);
        const newer = error.item.annotation;
        message.warning(
          `${error.message} It is now ${newer?.label === 'looks_correct' ? '👍' : '👎'}`
          + `${newer?.comment ? ` "${newer.comment}"` : ''}. Your draft is kept. Save again to replace it.`,
          8,
        );
        return { saved: false, current: error.item };
      }
      message.error(`Failed to save the annotation: ${errorText(error)}`);
      return { saved: false };
    }
  };

  const handleRemoveItem = async (itemId: string) => {
    if (!queueId) return;
    preparation.current++;
    try {
      await deleteQueueItem(queueId, itemId);
    } catch (error) {
      message.error(`Failed to remove the session: ${errorText(error)}`);
      await resync();
      return;
    }
    writes.current++;
    setLoaded(prev => prev?.queueId === queueId
      ? { ...prev, items: prev.items.filter(item => item.itemId !== itemId) }
      : prev);
    await reloadQueues();
  };

  const handleCreateQueue = async () => {
    const name = newQueueName.trim();
    if (!name || isCreating) return;
    const startedOn = queueIdRef.current;
    setIsCreating(true);
    let queue: AnnotationQueue;
    try {
      queue = await createAnnotationQueue(name);
    } catch (error) {
      message.error(`Failed to create the queue: ${errorText(error)}`);
      return;
    } finally {
      setIsCreating(false);
    }
    setNewQueueName('');
    setShowNewQueueInput(false);
    await reloadQueues();
    if (mountedRef.current && queueIdRef.current === startedOn && confirmDiscard()) {
      dirtyRef.current = false;
      selectQueue(queue.queueId);
    }
  };

  const handleDeleteQueue = async () => {
    const deleting = queueId;
    if (!deleting) return;
    try {
      await deleteAnnotationQueue(deleting);
    } catch (error) {
      message.error(`Failed to delete the queue: ${errorText(error)}`);
      await resync();
      return;
    }
    // A cancel keeps the editor open; it then says that its queue is gone.
    if (mountedRef.current && queueIdRef.current === deleting && confirmDiscard()) {
      dirtyRef.current = false;
      selectQueue(null);
    }
    await reloadQueues();
  };

  const completedItems = items.filter(item => (item.summary.totals?.turns ?? 0) > 0);

  const handleContinueToEvaluation = async () => {
    if (!goldenItem || !queueId) return;
    if (completedItems.length > MAX_EVALUATED_SESSIONS) {
      message.error(
        `An evaluation can include at most ${MAX_EVALUATED_SESSIONS} sessions. This queue has ${completedItems.length}. `
        + 'Remove sessions or move some to another queue.',
      );
      return;
    }
    const attempt = ++preparation.current;
    setIsPreparingEvaluation(true);

    try {
      const evalSet = await createQueueItemEvalSet(queueId, goldenItem.itemId, `golden_${goldenItem.sessionId}`);
      const evalSetFile = new File(
        [JSON.stringify(evalSet, null, 2)], `eval_set_${goldenItem.itemId}.json`, { type: 'application/json' },
      );
      // Item ids keep file names short; the saved document carries the session name.
      const traceFiles = await Promise.all(completedItems.map(async (item) => new File(
        [await getQueueItemTrace(queueId, item.itemId)], `trace_${item.itemId}.jsonl`, { type: 'application/json' },
      )));

      if (!mountedRef.current || attempt !== preparation.current) return;
      // Ask once, right before anything changes, so a cancel leaves every input as it was.
      if (!confirmDiscard()) return;
      dirtyRef.current = false;
      actions.setEvaluationOrigin('annotation-queue');
      actions.setEvalSet(evalSetFile);
      const loading = actions.setTraceFiles(traceFiles, { queueId, itemIds: completedItems.map((item) => item.itemId) });
      actions.setCurrentView('upload');
      await loading;
    } catch (error) {
      message.error(`Failed to prepare evaluation: ${errorText(error)}`);
    } finally {
      setIsPreparingEvaluation(false);
    }
  };

  return (
    <div style={{
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      overflow: 'hidden',
    }}>
      <div style={{
        padding: '24px 48px 0',
        flexShrink: 0,
      }}>
        <div style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'start',
          marginBottom: '20px',
        }}>
          <div>
            <h1 style={{
              fontSize: '28px', fontWeight: 700, marginBottom: '6px',
              color: 'var(--text-primary)', letterSpacing: '-0.5px',
            }}>
              Annotation Queues
            </h1>
            <p style={{ fontSize: '14px', color: 'var(--text-secondary)', margin: 0 }}>
              Review and annotate agent sessions before evaluation
            </p>
          </div>

        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '12px', marginBottom: '20px' }}>
          <div style={{ minWidth: '220px' }}>
            <Select
              value={queueId}
              onChange={(id) => { if (confirmDiscard()) { dirtyRef.current = false; selectQueue(id); } }}
              placeholder="Select a queue"
              style={{ width: '100%' }}
              options={annotationQueues.map(q => ({
                label: `${q.name} (${q.sessionIds.length})`,
                value: q.queueId,
              }))}
            />
          </div>

          {showNewQueueInput ? (
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
              <input
                autoFocus
                value={newQueueName}
                onChange={(e) => setNewQueueName(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') handleCreateQueue(); if (e.key === 'Escape') setShowNewQueueInput(false); }}
                placeholder="Queue name"
                maxLength={200}
                style={{
                  padding: '7px 12px', borderRadius: '8px',
                  border: '1.5px solid var(--border-default)',
                  background: 'var(--bg-primary)', color: 'var(--text-primary)',
                  fontSize: '13px', outline: 'none', width: '180px',
                }}
              />
              <button
                onClick={handleCreateQueue}
                disabled={isCreating}
                style={{
                  padding: '7px 14px', borderRadius: '8px',
                  background: 'var(--accent-primary)', border: 'none',
                  color: '#fff', fontSize: '13px', fontWeight: 600, cursor: 'pointer',
                }}
              >
                Create
              </button>
              <button
                onClick={() => setShowNewQueueInput(false)}
                style={{
                  padding: '7px 10px', borderRadius: '8px', background: 'transparent',
                  border: '1.5px solid var(--border)', color: 'var(--text-secondary)',
                  fontSize: '13px', cursor: 'pointer',
                }}
              >
                ×
              </button>
            </div>
          ) : (
            <button
              onClick={() => setShowNewQueueInput(true)}
              style={{
                padding: '7px 14px', borderRadius: '8px', background: 'transparent',
                border: '1.5px solid var(--border)', color: 'var(--text-secondary)',
                fontSize: '13px', fontWeight: 600, cursor: 'pointer', transition: 'all 0.2s',
              }}
            >
              + New Queue
            </button>
          )}

          {currentQueue && (
            <Popconfirm
              title={`Delete "${currentQueue.name}"?`}
              description="This deletes its saved sessions and annotations for everyone."
              okText="Delete"
              okButtonProps={{ danger: true }}
              onConfirm={handleDeleteQueue}
            >
              <button
                style={{
                  padding: '7px 14px', borderRadius: '8px', background: 'transparent',
                  border: '1.5px solid var(--border)', color: 'var(--text-secondary)',
                  fontSize: '13px', fontWeight: 600, cursor: 'pointer',
                }}
              >
                Delete Queue
              </button>
            </Popconfirm>
          )}
        </div>

        {goldenItem && (
          <div style={{
            padding: '20px 24px',
            background: 'linear-gradient(135deg, rgba(124, 58, 237, 0.08) 0%, rgba(168, 85, 247, 0.08) 100%)',
            borderRadius: '12px',
            marginBottom: '20px',
            border: '2px solid rgba(124, 58, 237, 0.2)',
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
          }}>
            <div>
              <div style={{ fontSize: '12px', fontWeight: 700, color: '#7C3AED', marginBottom: '6px', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                {completedItems.length > 1 ? 'Golden Run Selected' : 'EvalSet Selected'}
              </div>
              <p style={{ fontSize: '15px', fontWeight: 600, color: 'var(--text-primary)', marginBottom: '4px' }}>
                {goldenItem.sessionId}
              </p>
              <p style={{ fontSize: '13px', color: 'var(--text-secondary)', margin: 0 }}>
                {completedItems.length > 1
                  ? `Ready to evaluate ${completedItems.length - 1} session${completedItems.length - 1 !== 1 ? 's' : ''} against this baseline`
                  : 'Add more sessions to evaluate them against this baseline'}
              </p>
            </div>

            {completedItems.length > 1 && (
              <button
                onClick={handleContinueToEvaluation}
                disabled={isPreparingEvaluation}
                style={{
                  height: '44px', padding: '0 32px', borderRadius: '8px',
                  background: isPreparingEvaluation ? 'var(--bg-surface)' : 'var(--accent-primary)',
                  border: isPreparingEvaluation ? '1px solid var(--border-default)' : 'none',
                  color: isPreparingEvaluation ? 'var(--text-secondary)' : '#fff',
                  fontSize: '15px', fontWeight: 600,
                  cursor: isPreparingEvaluation ? 'not-allowed' : 'pointer',
                  opacity: isPreparingEvaluation ? 0.4 : 1,
                  transition: 'all 0.3s ease',
                  boxShadow: isPreparingEvaluation ? 'none' : '0 0 20px rgba(168, 85, 247, 0.3)',
                  whiteSpace: 'nowrap',
                }}
              >
                {isPreparingEvaluation ? 'Preparing...' : 'Continue to Evaluation →'}
              </button>
            )}
          </div>
        )}
      </div>

      {queuesLoaded && queuesError && (
        <div role="alert" style={{ margin: '0 48px 12px', fontSize: '13px', color: 'var(--status-failure)' }}>
          {queuesError}. The list may be out of date.{' '}
          <button onClick={reloadQueues} style={retryButtonStyle}>Retry</button>
        </div>
      )}

      <div style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
        {!queuesLoaded ? (
          <div style={{ padding: '80px 48px', textAlign: 'center' }}>
            {queuesError ? (
              <>
                <p role="alert" style={{ fontSize: '14px', color: 'var(--status-failure)', marginBottom: '12px' }}>
                  {queuesError}
                </p>
                <button onClick={reloadQueues} style={retryButtonStyle}>Retry</button>
              </>
            ) : (
              <p style={{ fontSize: '14px', color: 'var(--text-secondary)' }}>Loading queues...</p>
            )}
          </div>
        ) : selectedItem ? (
          <div style={{ height: '100%', overflow: 'hidden', display: 'flex', flexDirection: 'column' }}>
            {selectedRemoved && (
              <p role="alert" style={{ margin: '8px 48px', fontSize: '13px', color: 'var(--status-failure)' }}>
                This session is no longer in the queue. Someone removed it or deleted the queue. Copy your note before you close it.
              </p>
            )}
            <AnnotationDetailPanel
              key={selectedItem.itemId}
              queueId={selectedItem.queueId}
              item={selectedItem}
              onSave={(annotation, replaces) => handleSaveAnnotation(
                selectedItem.queueId, selectedItem.itemId, annotation, replaces,
              )}
              onClose={closeItem}
              onDirtyChange={setDirty}
            />
          </div>
        ) : !currentQueue ? (
          <div style={{
            padding: '80px 48px', textAlign: 'center',
          }}>
            <div style={{ fontSize: '48px', marginBottom: '16px', opacity: 0.6 }}>📋</div>
            <p style={{ fontSize: '18px', fontWeight: 600, color: 'var(--text-primary)', marginBottom: '8px' }}>
              No annotation queues yet
            </p>
            <p style={{ fontSize: '14px', color: 'var(--text-secondary)', maxWidth: '360px', margin: '0 auto 20px', lineHeight: '1.6' }}>
              Add sessions from the live view or create a queue above to get started
            </p>
            <button
              onClick={() => setShowNewQueueInput(true)}
              style={{
                padding: '10px 24px', borderRadius: '8px', background: 'var(--accent-primary)',
                border: 'none', color: '#fff', fontSize: '14px', fontWeight: 600, cursor: 'pointer',
              }}
            >
              Create a queue
            </button>
          </div>
        ) : (
          <div style={{ padding: '0 48px 24px' }}>
            {!current ? (
              <p style={{ fontSize: '14px', color: 'var(--text-secondary)' }}>Loading sessions...</p>
            ) : current.error ? (
              <p role="alert" style={{ fontSize: '14px', color: 'var(--status-failure)' }}>
                Failed to load this queue: {current.error}{' '}
                <button onClick={resync} style={retryButtonStyle}>Retry</button>
              </p>
            ) : items.length === 0 ? (
              <div style={{
                padding: '60px 40px', textAlign: 'center',
                background: 'var(--card-bg)', borderRadius: '16px',
                border: '2px dashed var(--border)',
              }}>
                <p style={{ fontSize: '16px', fontWeight: 600, color: 'var(--text-primary)', marginBottom: '8px' }}>
                  Queue is empty
                </p>
                <p style={{ fontSize: '14px', color: 'var(--text-secondary)' }}>
                  Add sessions from the live view using the "Add to Queue" button
                </p>
              </div>
            ) : (
              <div>
                <div style={{
                  padding: '10px 14px', marginBottom: '16px',
                  background: 'rgba(124, 58, 237, 0.05)',
                  borderRadius: '8px', border: '1px solid rgba(124, 58, 237, 0.2)',
                  display: 'flex', gap: '16px', alignItems: 'center', justifyContent: 'space-between',
                }}>
                  <span style={{ fontSize: '13px', color: 'var(--text-secondary)', fontWeight: 600 }}>
                    {items.length} session{items.length !== 1 ? 's' : ''} · {items.filter(i => i.annotation).length} annotated
                  </span>
                  <span style={{ fontSize: '12px', color: 'var(--text-tertiary)' }}>
                    Click a row to annotate · Click "Set as EvalSet" to select a golden run
                  </span>
                </div>

                <AnnotationTable
                  queueId={currentQueue.queueId}
                  items={items}
                  onSelectItem={(itemId) => setOpenedItem(items.find((item) => item.itemId === itemId) ?? null)}
                  selectedGoldenId={selectedGoldenId}
                  onSelectGolden={(itemId) => {
                    preparation.current++;
                    setSelectedGoldenId(selectedGoldenId === itemId ? null : itemId);
                  }}
                  onRemoveItem={handleRemoveItem}
                />
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
