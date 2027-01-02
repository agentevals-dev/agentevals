import React, { useCallback, useState, useMemo, useEffect, useRef } from 'react';
import type { ReactNode } from 'react';
import { TraceContext } from './TraceContext';
import type { PreparedEvaluation, TraceState } from './TraceContext';
import type { ViewType, EvalConfig, EvalSet, EvalSetMetadata, EvalCase } from '../lib/types';
import { isComplete } from '../lib/liveSessions';
import type { Session } from '../lib/liveSessions';
import { evaluateTracesStreaming, convertTraces, getConfig, healthCheck, listAnnotationQueues, loadMetrics } from '../api/client';
import { groupAnnotationsByTrace } from '../lib/run-annotations';
import { buildEvalConfig } from '../lib/eval-config';

interface TraceProviderProps {
  children: ReactNode;
}

export const TraceProvider: React.FC<TraceProviderProps> = ({ children }) => {
  const [state, setState] = useState<TraceState>({
    traceFiles: [],
    evalSetFile: null,
    selectedEvaluatorNames: ['tool_trajectory_avg_score'],
    judgeModel: 'gemini-2.5-flash',
    threshold: 0.8,
    trajectoryMatchType: 'EXACT',
    traceMetadata: new Map(),
    isLoadingMetadata: false,
    metadataError: null,
    apiKeyStatus: null,
    isEvaluating: false,
    progressMessage: '',
    results: [],
    errors: [],
    annotationWarning: null,
    tableRows: new Map(),
    expectedTraceCount: 0,
    currentView: 'welcome',
    evaluationOrigin: null,
    selectedTraceId: null,
    goldenTraceId: null,
    version: null,
    streamingSessions: new Map(),
    annotationQueues: [],
    queuesLoaded: false,
    queuesError: null,
    currentAnnotationQueueId: null,
    annotationSource: null,
    restoreQueueSelection: false,
    builderEvalSet: null,
    builderSelectedTraceIds: [],
  });

  const leaveGuard = useRef<(() => boolean) | null>(null);
  // Queue lists load from several places; only the newest request may set the state.
  const queueRequest = useRef(0);
  const conversionRequest = useRef(0);
  const loadQueues = useCallback(async () => {
    const request = ++queueRequest.current;
    try {
      const annotationQueues = await listAnnotationQueues();
      if (request !== queueRequest.current) return;
      setState(prev => ({ ...prev, annotationQueues, queuesLoaded: true, queuesError: null }));
    } catch (error) {
      if (request !== queueRequest.current) return;
      const reason = error instanceof Error ? error.message : 'Unknown error';
      setState(prev => ({ ...prev, queuesError: `Failed to load queues: ${reason}` }));
    }
  }, []);

  useEffect(() => {
    getConfig()
      .then((cfg) => setState((prev) => ({ ...prev, apiKeyStatus: cfg.apiKeys })))
      .catch(() => {});
    healthCheck()
      .then((data) => setState((prev) => ({ ...prev, version: data.version ?? null })))
      .catch(() => {});
    void loadQueues();
  }, [loadQueues]);

  const loadTraceFiles = useCallback(async (
    files: File[],
    changes: Partial<Pick<TraceState,
      'evaluationOrigin' | 'evalSetFile' | 'goldenTraceId' | 'annotationSource' | 'restoreQueueSelection' | 'currentView'
    >>,
  ) => {
    // Only the newest file set may write its metadata; an older conversion can finish last.
    const request = ++conversionRequest.current;
    setState((prev) => ({
      ...prev,
      traceFiles: files,
      traceMetadata: new Map(),
      metadataError: null,
      isLoadingMetadata: true,
      ...changes,
    }));

    try {
      const response = await convertTraces(files, 'auto');
      const metadataMap = new Map();
      for (const entry of response.traces) {
        metadataMap.set(entry.traceId, {
          traceId: entry.traceId,
          sessionId: entry.metadata?.sessionName || entry.metadata?.agentName || entry.traceId.substring(0, 12),
          agentName: entry.metadata?.agentName,
          startTime: entry.metadata?.startTime,
          model: entry.metadata?.model,
          userInputPreview: entry.metadata?.userInputPreview,
          finalOutputPreview: entry.metadata?.finalOutputPreview,
          invocations: entry.invocations,
        });
      }
      if (request !== conversionRequest.current) return;
      setState((prev) => ({ ...prev, traceMetadata: metadataMap, isLoadingMetadata: false }));
    } catch (error) {
      console.error('Failed to convert traces:', error);
      if (request !== conversionRequest.current) return;
      setState((prev) => ({
        ...prev,
        isLoadingMetadata: false,
        metadataError: error instanceof Error ? error.message : 'Failed to convert trace files',
      }));
    }
  }, []);

  const actions = useMemo(
    () => ({
      prepareEvaluation: async (inputs: PreparedEvaluation) => {
        if (leaveGuard.current && !leaveGuard.current()) return;
        await loadTraceFiles(inputs.traceFiles, {
          currentView: 'upload',
          evaluationOrigin: inputs.origin,
          restoreQueueSelection: inputs.origin === 'annotation-queue',
          evalSetFile: inputs.evalSetFile,
          goldenTraceId: inputs.goldenTraceId,
          annotationSource: inputs.origin === 'annotation-queue' ? inputs.annotationSource : null,
        });
      },

      retryMetadata: () => loadTraceFiles(state.traceFiles, {}),

      // On edits the server checks each trace against its saved queue copy.
      setTraceFiles: (files: File[], change: 'replace' | 'edit') =>
        loadTraceFiles(files, change === 'replace' ? { annotationSource: null, goldenTraceId: null } : {}),

      setEvalSet: (file: File | null, change: 'replace' | 'edit') =>
        setState(prev => ({ ...prev, evalSetFile: file, goldenTraceId: change === 'edit' ? prev.goldenTraceId : null })),

      toggleEvaluatorName: (evaluatorName: string) =>
        setState((prev) => ({
          ...prev,
          selectedEvaluatorNames: prev.selectedEvaluatorNames.includes(evaluatorName)
            ? prev.selectedEvaluatorNames.filter((name) => name !== evaluatorName)
            : [...prev.selectedEvaluatorNames, evaluatorName],
        })),

      setJudgeModel: (model: string) =>
        setState((prev) => ({ ...prev, judgeModel: model })),

      setThreshold: (threshold: number) =>
        setState((prev) => ({ ...prev, threshold })),

      setTrajectoryMatchType: (matchType: string) =>
        setState((prev) => ({ ...prev, trajectoryMatchType: matchType })),

      runEvaluation: async () => {
        const source = state.annotationSource;
        const initialRows = new Map();
        const metadataArray = Array.from(state.traceMetadata.values());

        for (let i = 0; i < metadataArray.length; i++) {
          const metadata = metadataArray[i];
          initialRows.set(metadata.traceId, {
            traceId: metadata.traceId,
            sessionId: metadata.sessionId,
            status: 'loading' as const,
            agentName: metadata.agentName,
            startTime: metadata.startTime,
            model: metadata.model,
            userInputPreview: metadata.userInputPreview,
            finalOutputPreview: metadata.finalOutputPreview,
            invocations: metadata.invocations,
            metricResults: new Map(),
            conversionWarnings: [],
          });
        }

        setState((prev) => ({
          ...prev,
          isEvaluating: true,
          restoreQueueSelection: !!source,
          progressMessage: '',
          errors: [],
          annotationWarning: null,
          results: [],
          tableRows: initialRows,
          expectedTraceCount: state.traceFiles.length,
          currentView: 'dashboard',
        }));

        try {
          const evalConfig: EvalConfig = buildEvalConfig({
            selectedEvaluatorNames: state.selectedEvaluatorNames,
            judgeModel: state.judgeModel,
            threshold: state.threshold,
            trajectoryMatchType: state.trajectoryMatchType,
            metrics: await loadMetrics().catch(() => []),
          });

          await evaluateTracesStreaming(
            state.traceFiles,
            state.evalSetFile,
            evalConfig,
            (message) => {
              setState((prev) => ({ ...prev, progressMessage: message }));
            },
            (traceId, _status, partialResult) => {
              setState((prev) => {
                if (!partialResult) return prev;

                const newRows = new Map(prev.tableRows);
                // Evaluation groups traces into conversations; drop rows of the other members so a
                // group shows once, under its earliest trace.
                for (const memberId of partialResult.traceIds ?? []) {
                  if (memberId !== traceId) newRows.delete(memberId);
                }
                const existingRow = newRows.get(traceId);
                const metadata = prev.traceMetadata.get(traceId);

                const existingMetrics = existingRow?.metricResults || new Map();
                partialResult.metricResults.forEach(mr => {
                  existingMetrics.set(mr.metricName, mr);
                });

                const allMetricsComplete = prev.selectedEvaluatorNames.length === partialResult.metricResults.length;

                newRows.set(traceId, {
                  traceId,
                  sessionId: partialResult.sessionId ?? existingRow?.sessionId ?? metadata?.sessionId,
                  status: allMetricsComplete ? 'complete' : 'loading',
                  agentName: partialResult.agentName ?? existingRow?.agentName ?? metadata?.agentName,
                  agentId: partialResult.agentId ?? existingRow?.agentId,
                  startTime: partialResult.startTime ?? existingRow?.startTime ?? metadata?.startTime,
                  model: partialResult.model ?? existingRow?.model ?? metadata?.model,
                  responseModel: partialResult.responseModel ?? existingRow?.responseModel,
                  provider: partialResult.provider ?? existingRow?.provider,
                  userInputPreview: partialResult.userInputPreview ?? existingRow?.userInputPreview ?? metadata?.userInputPreview,
                  finalOutputPreview: partialResult.finalOutputPreview ?? existingRow?.finalOutputPreview ?? metadata?.finalOutputPreview,
                  invocations: metadata?.invocations,
                  metricResults: existingMetrics,
                  numInvocations: partialResult.numInvocations,
                  conversionWarnings: partialResult.conversionWarnings,
                  performanceMetrics: partialResult.performanceMetrics,
                });

                const newResults = [...prev.results];
                const existingResultIndex = newResults.findIndex(r => r.traceId === traceId);

                const resultWithSessionId = {
                  ...partialResult,
                  sessionId: partialResult.sessionId ?? metadata?.sessionId,
                };

                if (existingResultIndex >= 0) {
                  newResults[existingResultIndex] = resultWithSessionId;
                } else {
                  newResults.push(resultWithSessionId);
                }

                return {
                  ...prev,
                  tableRows: newRows,
                  results: newResults,
                };
              });
            },
            (result, annotations, annotationWarning) => {
              setState((prev) => {
                const rawTraceResults = Array.isArray(result?.traceResults)
                  ? result.traceResults
                  : Array.isArray((result as unknown as { trace_results?: unknown }).trace_results)
                    ? ((result as unknown as { trace_results: typeof result.traceResults }).trace_results)
                    : null;

                if (rawTraceResults === null) {
                  return {
                    ...prev,
                    isEvaluating: false,
                    progressMessage: '',
                    errors: [
                      ...(Array.isArray(result?.errors) ? result.errors : []),
                      'Evaluation completed without trace results. The server response was malformed.',
                    ],
                  };
                }

                const errors = Array.isArray(result?.errors) ? result.errors : [];
                // A judge can error on a candidate even when the run has no top-level errors.
                const evaluationFailed = errors.length > 0 || rawTraceResults.some(tr =>
                  tr.traceId !== state.goldenTraceId && tr.metricResults?.some(metric => metric.error)
                );
                const resultsWithSessionId = rawTraceResults.map(tr => ({
                  ...tr,
                  sessionId: prev.traceMetadata.get(tr.traceId)?.sessionId,
                }));

                const annotationsByTrace = groupAnnotationsByTrace(annotations ?? []);
                const mergedRows = new Map(prev.tableRows);
                for (const [traceId, row] of mergedRows) {
                  mergedRows.set(traceId, { ...row, annotations: annotationsByTrace.get(traceId) ?? [] });
                }

                return {
                  ...prev,
                  isEvaluating: false,
                  progressMessage: '',
                  annotationWarning,
                  // Keep the source for reruns, but retire only the selection that finished.
                  restoreQueueSelection: prev.annotationSource === source ? evaluationFailed : prev.restoreQueueSelection,
                  results: resultsWithSessionId,
                  errors,
                  tableRows: mergedRows,
                };
              });
            },
            (error) => {
              setState((prev) => ({
                ...prev,
                isEvaluating: false,
                progressMessage: '',
                errors: [error.message],
              }));
            },
            source,
            state.goldenTraceId,
          );
        } catch (error) {
          setState((prev) => ({
            ...prev,
            isEvaluating: false,
            progressMessage: '',
            errors: [error instanceof Error ? error.message : 'Unknown error occurred'],
          }));
        }
      },

      setCurrentView: (view: ViewType) => {
        if (leaveGuard.current && !leaveGuard.current()) return;
        setState((prev) => ({ ...prev, currentView: view }));
      },

      setLeaveGuard: (guard: (() => boolean) | null) => {
        leaveGuard.current = guard;
      },

      setStreamingSessions: (updater: (prev: Map<string, Session>) => Map<string, Session>) =>
        setState((prev) => ({ ...prev, streamingSessions: updater(prev.streamingSessions) })),

      removeSession: (sessionId: string) =>
        setState((prev) => {
          const newMap = new Map(prev.streamingSessions);
          newMap.delete(sessionId);
          return { ...prev, streamingSessions: newMap };
        }),

      clearAllSessions: () =>
        setState((prev) => ({
          ...prev,
          streamingSessions: new Map(
            [...prev.streamingSessions].filter(([, s]) => !isComplete(s))
          ),
        })),

      selectTrace: (traceId: string | null) =>
        setState((prev) => ({ ...prev, selectedTraceId: traceId })),

      clearResults: () =>
        setState((prev) => ({
          ...prev,
          results: [],
          errors: [],
          annotationWarning: null,
          goldenTraceId: null,
          currentView: 'upload',
        })),

      refreshAnnotationQueues: loadQueues,

      setCurrentAnnotationQueueId: (id: string | null) =>
        setState((prev) => ({ ...prev, currentAnnotationQueueId: id })),


      // Builder actions
      setBuilderEvalSet: (evalSet: EvalSet | null) =>
        setState((prev) => ({ ...prev, builderEvalSet: evalSet })),

      updateEvalSetMetadata: (metadata: Partial<EvalSetMetadata>) =>
        setState((prev) => ({
          ...prev,
          builderEvalSet: prev.builderEvalSet
            ? { ...prev.builderEvalSet, ...metadata }
            : null,
        })),

      updateEvalCase: (caseIndex: number, evalCase: EvalCase) =>
        setState((prev) => {
          if (!prev.builderEvalSet) return prev;
          const newCases = [...prev.builderEvalSet.eval_cases];
          newCases[caseIndex] = evalCase;
          return {
            ...prev,
            builderEvalSet: { ...prev.builderEvalSet, eval_cases: newCases },
          };
        }),

      addEvalCase: (evalCase: EvalCase) =>
        setState((prev) => {
          if (!prev.builderEvalSet) return prev;
          return {
            ...prev,
            builderEvalSet: {
              ...prev.builderEvalSet,
              eval_cases: [...prev.builderEvalSet.eval_cases, evalCase],
            },
          };
        }),

      removeEvalCase: (caseIndex: number) =>
        setState((prev) => {
          if (!prev.builderEvalSet) return prev;
          const newCases = prev.builderEvalSet.eval_cases.filter(
            (_, idx) => idx !== caseIndex
          );
          return {
            ...prev,
            builderEvalSet: { ...prev.builderEvalSet, eval_cases: newCases },
          };
        }),
    }),
    [loadQueues, loadTraceFiles, state.traceFiles, state.traceMetadata, state.evalSetFile, state.selectedEvaluatorNames, state.judgeModel, state.threshold, state.trajectoryMatchType, state.annotationSource, state.goldenTraceId]
  );

  return (
    <TraceContext.Provider value={{ state, actions }}>
      {children}
    </TraceContext.Provider>
  );
};
