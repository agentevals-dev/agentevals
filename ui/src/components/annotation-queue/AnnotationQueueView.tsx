import { useCallback, useEffect, useRef, useState } from 'react';
import { message, Popconfirm, Select } from 'antd';
import { useTraceContext } from '../../context/TraceContext';
import { AnnotationTable } from './AnnotationTable';
import { AnnotationDetailPanel } from './AnnotationDetailPanel';
import type { Annotation, AnnotationQueue, AnnotationQueueItem } from '../../lib/types';
import {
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

const errorText = (error: unknown) => (error instanceof Error ? error.message : 'Unknown error');

export function AnnotationQueueView() {
  const { state, actions } = useTraceContext();
  const { annotationQueues, currentAnnotationQueueId } = state;
  const { refreshAnnotationQueues } = actions;

  const [loaded, setLoaded] = useState<{ queueId: string; items: AnnotationQueueItem[]; error?: string } | null>(null);
  const [selectedItemId, setSelectedItemId] = useState<string | null>(null);
  const [selectedGoldenId, setSelectedGoldenId] = useState<string | null>(null);
  const [isPreparingEvaluation, setIsPreparingEvaluation] = useState(false);
  const [newQueueName, setNewQueueName] = useState('');
  const [showNewQueueInput, setShowNewQueueInput] = useState(false);

  const currentQueue = annotationQueues.find(q => q.queueId === currentAnnotationQueueId)
    || annotationQueues[0]
    || null;
  const queueId = currentQueue?.queueId;
  const current = loaded && loaded.queueId === queueId ? loaded : null;
  const items = current?.items ?? [];
  const selectedItem = items.find(item => item.itemId === selectedItemId) ?? null;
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
    listQueueItems(queueId)
      .then((loadedItems) => active && setLoaded({ queueId, items: loadedItems }))
      .catch((error) => active && setLoaded({ queueId, items: [], error: errorText(error) }));
    return () => { active = false; };
  }, [queueId, itemsReload]);

  const dirtyRef = useRef(false);
  const setDirty = useCallback((dirty: boolean) => { dirtyRef.current = dirty; }, []);
  const confirmDiscard = () => !dirtyRef.current || window.confirm('Discard the unsaved annotation?');

  const closeItem = () => {
    if (!confirmDiscard()) return;
    dirtyRef.current = false;
    setSelectedItemId(null);
  };

  const selectQueue = (id: string | null) => {
    actions.setCurrentAnnotationQueueId(id);
    setSelectedItemId(null);
    setSelectedGoldenId(null);
  };

  const handleSaveAnnotation = async (itemId: string, annotation: Pick<Annotation, 'label' | 'comment'>) => {
    if (!queueId) return false;
    let updated: AnnotationQueueItem;
    try {
      updated = await annotateQueueItem(queueId, itemId, annotation);
    } catch (error) {
      message.error(`Failed to save the annotation: ${errorText(error)}`);
      await resync();
      return false;
    }
    setLoaded(prev => prev?.queueId === queueId
      ? { ...prev, items: prev.items.map(item => (item.itemId === itemId ? updated : item)) }
      : prev);
    return true;
  };

  const handleRemoveItem = async (itemId: string) => {
    if (!queueId) return;
    try {
      await deleteQueueItem(queueId, itemId);
    } catch (error) {
      message.error(`Failed to remove the session: ${errorText(error)}`);
      await resync();
      return;
    }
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
    if (queueIdRef.current === startedOn) selectQueue(queue.queueId);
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
    if (queueIdRef.current === deleting) selectQueue(null);
    await reloadQueues();
  };

  const completedItems = items.filter(item => (item.summary.totals?.turns ?? 0) > 0);

  const handleContinueToEvaluation = async () => {
    if (!goldenItem || !queueId || !confirmDiscard()) return;
    setIsPreparingEvaluation(true);

    try {
      const evalSet = await createQueueItemEvalSet(queueId, goldenItem.itemId, `golden_${goldenItem.sessionId}`);
      const evalSetFile = new File(
        [JSON.stringify(evalSet, null, 2)], `eval_set_${goldenItem.sessionId}.json`, { type: 'application/json' },
      );
      const traceFiles = await Promise.all(completedItems.map(async (item) => new File(
        [await getQueueItemTrace(queueId, item.itemId)], `trace_${item.sessionId}.jsonl`, { type: 'application/json' },
      )));

      const pendingAnnotations = new Map<string, Annotation>();
      for (const item of completedItems) {
        // Results are keyed by the earliest trace, which the summary lists first.
        if (item.annotation) pendingAnnotations.set(item.summary.traceIds[0], item.annotation);
      }

      actions.setPendingAnnotations(pendingAnnotations, queueId);
      actions.setEvaluationOrigin('annotation-queue');
      await actions.setTraceFiles(traceFiles);
      actions.setEvalSet(evalSetFile);
      actions.setCurrentView('upload');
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
        ) : selectedItem ? (
          <div style={{ height: '100%', overflow: 'hidden' }}>
            <AnnotationDetailPanel
              key={selectedItem.itemId}
              queueId={currentQueue.queueId}
              item={selectedItem}
              onSave={(annotation) => handleSaveAnnotation(selectedItem.itemId, annotation)}
              onClose={closeItem}
              onDirtyChange={setDirty}
            />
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
                  onSelectItem={setSelectedItemId}
                  selectedGoldenId={selectedGoldenId}
                  onSelectGolden={(itemId) => setSelectedGoldenId(selectedGoldenId === itemId ? null : itemId)}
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
