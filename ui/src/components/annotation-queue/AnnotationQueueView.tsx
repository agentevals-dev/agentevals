import { useCallback, useEffect, useRef, useState } from 'react';
import { message, Popconfirm, Select } from 'antd';
import { useEvaluationPreparation } from '../../context/useEvaluationPreparation';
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
} from '../../api/client';
import { errorText, useQueueItems } from './useQueueItems';

const retryButtonStyle = {
  padding: '6px 14px', borderRadius: '8px', background: 'transparent',
  border: '1.5px solid var(--border)', color: 'var(--text-primary)',
  fontSize: '13px', fontWeight: 600, cursor: 'pointer',
} as const;

// The server accepts at most 1,000 files in one upload, and the golden eval set is one of them.
const MAX_EVALUATED_SESSIONS = 999;

export function AnnotationQueueView() {
  const { state, actions } = useTraceContext();
  const { annotationQueues, currentAnnotationQueueId, queuesLoaded, queuesError } = state;
  const localDevelopmentLink = (
    <div style={{ marginTop: '12px' }}>
      <button
        type="button"
        onClick={() => actions.setCurrentView('streaming')}
        style={{ background: 'none', border: 'none', color: 'var(--accent-primary)', cursor: 'pointer', fontSize: '14px' }}
      >
        Go to Local Development →
      </button>
    </div>
  );
  const reloadQueues = actions.refreshAnnotationQueues;

  // The item as it was when opened, so its editor and draft outlive a refresh that drops it.
  const [openedItem, setOpenedItem] = useState<AnnotationQueueItem | null>(null);
  const [newQueueName, setNewQueueName] = useState('');
  const [showNewQueueInput, setShowNewQueueInput] = useState(false);

  const currentQueue = annotationQueues.find(q => q.queueId === currentAnnotationQueueId)
    || annotationQueues[0]
    || null;
  const queueId = currentQueue?.queueId;
  const prepared = state.restoreQueueSelection && state.annotationSource?.queueId === queueId ? state.annotationSource : null;
  // Local choices override the last prepared selection until the user switches queues.
  const [selection, setSelection] = useState<{ referenceId: string | null; ids: Set<string> }>();
  const { referenceId, ids: selectedIds } = selection ?? {
    referenceId: prepared?.items.find(item => item.primaryTraceId === state.goldenTraceId)?.itemId,
    ids: new Set(prepared?.items.map(item => item.itemId)),
  };
  const membership = currentQueue?.sessionIds.join('\n');
  const { current, reload: reloadItems, replaceItem, removeItem } = useQueueItems(queueId, membership);
  const items = current?.items ?? [];
  const listedItem = items.find(item => item.itemId === openedItem?.itemId) ?? null;
  const selectedItem = listedItem ?? openedItem;
  // The draft stays with its own queue, also when that queue was deleted and another one shows.
  const selectedRemoved = !!openedItem
    && (openedItem.queueId !== queueId || (!listedItem && !!current && !current.error));
  const goldenItem = items.find(item => item.itemId === referenceId) ?? null;

  const { isPreparingEvaluation, startPreparation, cancelPreparation } = useEvaluationPreparation(goldenItem?.itemId);

  const [pendingDeletes, setPendingDeletes] = useState(0);
  const [isCreating, setIsCreating] = useState(false);
  const queueIdRef = useRef(queueId);
  useEffect(() => { queueIdRef.current = queueId; }, [queueId]);

  // After a failed change, show what the server holds now: someone else may have deleted it.
  const resync = async () => {
    await reloadQueues();
    reloadItems();
  };

  useEffect(() => {
    void reloadQueues();
  }, [reloadQueues]);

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

  const selectQueue = (id: string | null) => {
    actions.setCurrentAnnotationQueueId(id);
    setOpenedItem(null);
    setSelection(undefined);
  };

  // Returns the item the editor now builds on: the saved one, or the newer one after a conflict.
  const handleSaveAnnotation = async (
    queueId: string,
    itemId: string,
    annotation: Pick<Annotation, 'label' | 'comment'>,
    replaces: string | null,
  ): Promise<{ saved: boolean; current?: AnnotationQueueItem }> => {
    try {
      const updated = await annotateQueueItem(queueId, itemId, annotation, replaces);
      replaceItem(queueId, updated);
      return { saved: true, current: updated };
    } catch (error) {
      if (error instanceof AnnotationConflictError) {
        // The editor keeps the draft; the next save replaces the newer annotation on purpose.
        replaceItem(queueId, error.item);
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

  const handleDelete = async (target: 'queue' | { itemId: string }) => {
    if (!queueId) return;
    cancelPreparation();
    setPendingDeletes(n => n + 1);
    try {
      if (target === 'queue') {
        await deleteAnnotationQueue(queueId);
        // A cancel keeps the editor open; it then says that its queue is gone.
        if (mountedRef.current && queueIdRef.current === queueId && confirmDiscard()) {
          dirtyRef.current = false;
          selectQueue(null);
        }
      } else {
        await deleteQueueItem(queueId, target.itemId);
        removeItem(queueId, target.itemId);
      }
      await reloadQueues();
    } catch (error) {
      const action = target === 'queue' ? 'delete the queue' : 'remove the session';
      message.error(`Failed to ${action}: ${errorText(error)}`);
      await resync();
    } finally {
      setPendingDeletes(n => n - 1);
    }
  };

  const completedItems = items.filter(item => (item.summary.totals?.turns ?? 0) > 0);

  const candidates = completedItems.filter(item => item !== goldenItem && selectedIds.has(item.itemId));
  const canContinue = candidates.length > 0 && !isPreparingEvaluation && pendingDeletes === 0;

  const handleContinueToEvaluation = async () => {
    if (!goldenItem || !queueId || !canContinue) return;
    const evaluationItems = [goldenItem, ...candidates];
    if (evaluationItems.length > MAX_EVALUATED_SESSIONS) {
      message.error(
        `Select at most ${MAX_EVALUATED_SESSIONS - 1} sessions to evaluate against the reference.`,
      );
      return;
    }
    // An earlier run finishing must not clear the reference during this download.
    setSelection({ referenceId: goldenItem.itemId, ids: selectedIds });
    const attempt = startPreparation();

    try {
      const evalSet = await createQueueItemEvalSet(
        queueId, goldenItem.itemId, `golden_${goldenItem.sessionId}`, attempt.signal,
      );
      if (attempt.signal.aborted) return;
      const evalSetFile = new File(
        [JSON.stringify(evalSet, null, 2)], `eval_set_${goldenItem.itemId}.json`, { type: 'application/json' },
      );
      // Item ids keep file names short; the saved document carries the session name.
      const traceFiles = await Promise.all(evaluationItems.map(async (item) => new File(
        [await getQueueItemTrace(queueId, item.itemId, attempt.signal)], `trace_${item.itemId}.jsonl`, { type: 'application/json' },
      )));

      if (attempt.signal.aborted) return;
      await actions.prepareEvaluation({
        origin: 'annotation-queue',
        traceFiles,
        evalSetFile,
        goldenTraceId: goldenItem.primaryTraceId,
        annotationSource: {
          queueId,
          items: evaluationItems.map(({ itemId, sessionId, primaryTraceId }) => ({ itemId, sessionId, primaryTraceId })),
        },
      });
    } catch (error) {
      if (attempt.signal.aborted) return;
      message.error(`Failed to prepare evaluation: ${errorText(error)}`);
      void resync();
    } finally {
      attempt.finish();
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
              onConfirm={() => handleDelete('queue')}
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
            display: 'flex', flexWrap: 'wrap', gap: '12px', overflowWrap: 'anywhere',
            justifyContent: 'space-between',
            alignItems: 'center',
          }}>
            <div>
              <div style={{ fontSize: '12px', fontWeight: 700, color: '#7C3AED', marginBottom: '6px', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                EvalSet for this run
              </div>
              <p style={{ fontSize: '15px', fontWeight: 600, color: 'var(--text-primary)', marginBottom: '4px' }}>
                {goldenItem.sessionId}
              </p>
              <p style={{ fontSize: '13px', color: 'var(--text-secondary)', margin: 0 }}>
                {completedItems.length > 1
                  ? `${candidates.length} of ${completedItems.length - 1} sessions selected for evaluation`
                  : 'Add another session to evaluate against this reference'}
              </p>
            </div>

            {completedItems.length > 1 && (
              <button
                onClick={handleContinueToEvaluation}
                disabled={!canContinue}
                style={{
                  height: '44px', padding: '0 32px', borderRadius: '8px',
                  background: canContinue ? 'var(--accent-primary)' : 'var(--bg-surface)',
                  border: isPreparingEvaluation ? '1px solid var(--border-default)' : 'none',
                  color: canContinue ? '#fff' : 'var(--text-secondary)',
                  fontSize: '15px', fontWeight: 600,
                  cursor: canContinue ? 'pointer' : 'not-allowed',
                  opacity: canContinue ? 1 : 0.6,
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
              Create a queue or add sessions from Local Development.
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
            {localDevelopmentLink}
          </div>
        ) : (
          <div style={{ height: '100%', overflowY: 'auto', padding: '0 48px 24px' }}>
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
                  Select "+ Queue" on a completed session in Local Development.
                </p>
                {localDevelopmentLink}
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
                    Click a row to annotate · {goldenItem
                      ? 'Check the conversations to grade'
                      : 'Choose “Set as EvalSet” to pick a reference, then select sessions'}
                  </span>
                </div>

                <AnnotationTable
                  queueId={currentQueue.queueId}
                  items={items}
                  onSelectItem={(itemId) => setOpenedItem(items.find((item) => item.itemId === itemId) ?? null)}
                  selectedGoldenId={goldenItem?.itemId ?? null}
                  selectedIds={candidates.map(item => item.itemId)}
                  onSelectSessions={(ids) => {
                    cancelPreparation();
                    setSelection({ referenceId: goldenItem?.itemId ?? null, ids: new Set(ids) });
                  }}
                  onSelectGolden={(itemId) => {
                    cancelPreparation();
                    setSelection({
                      referenceId: goldenItem?.itemId === itemId ? null : itemId,
                      ids: goldenItem
                        ? new Set([...selectedIds, goldenItem.itemId])
                        : new Set(completedItems.map(item => item.itemId)),
                    });
                  }}
                  onRemoveItem={itemId => handleDelete({ itemId })}
                />
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
