import { createContext, useContext } from 'react';
import type { TraceResult, ViewType, EvalSet, EvalSetMetadata, EvalCase, TraceTableRow, AnnotationQueue, AnnotationSource } from '../lib/types';
import type { Session } from '../lib/liveSessions';
import type { TraceMetadata } from '../lib/trace-metadata';

export interface ApiKeyStatus {
  google: boolean;
  anthropic: boolean;
  openai: boolean;
}

export interface TraceState {
  // Upload state
  traceFiles: File[];
  evalSetFile: File | null;
  selectedEvaluatorNames: string[];
  judgeModel: string;
  threshold: number;
  trajectoryMatchType: string;
  traceMetadata: Map<string, TraceMetadata>;
  isLoadingMetadata: boolean;
  metadataError: string | null;
  apiKeyStatus: ApiKeyStatus | null;

  // Evaluation state
  isEvaluating: boolean;
  progressMessage: string;
  results: TraceResult[];
  errors: string[];
  annotationWarning: string | null;
  tableRows: Map<string, TraceTableRow>;
  expectedTraceCount: number;

  // UI state
  currentView: ViewType;
  evaluationOrigin: ViewType | null;
  selectedTraceId: string | null;
  // Trace id of the golden/reference session in the current results, if any.
  // Plotted in the performance charts but excluded from pass/fail scoring.
  goldenTraceId: string | null;
  version: string | null;

  // Streaming state
  streamingSessions: Map<string, Session>;

  // Annotation queue state
  annotationQueues: AnnotationQueue[];
  queuesLoaded: boolean;
  queuesError: string | null;
  currentAnnotationQueueId: string | null;
  annotationSource: AnnotationSource | null;
  restoreQueueSelection: boolean;

  // Builder state
  builderEvalSet: EvalSet | null;
  builderSelectedTraceIds: string[];
}

export type PreparedEvaluation = {
  traceFiles: File[];
  evalSetFile: File;
  goldenTraceId: string | null;
} & (
  | { origin: 'annotation-queue'; annotationSource: AnnotationSource }
  | { origin: 'streaming' }
);

export interface TraceContextType {
  state: TraceState;
  actions: {
    prepareEvaluation: (inputs: PreparedEvaluation) => Promise<void>;
    retryMetadata: () => Promise<void>;
    setTraceFiles: (files: File[], change: 'replace' | 'edit') => Promise<void>;
    setEvalSet: (file: File | null, change: 'replace' | 'edit') => void;
    toggleEvaluatorName: (evaluatorName: string) => void;
    setJudgeModel: (model: string) => void;
    setThreshold: (threshold: number) => void;
    setTrajectoryMatchType: (matchType: string) => void;
    runEvaluation: () => Promise<void>;
    setCurrentView: (view: ViewType) => void;
    // Asked before every page change. Return false to stay.
    setLeaveGuard: (guard: (() => boolean) | null) => void;
    setStreamingSessions: (updater: (prev: Map<string, Session>) => Map<string, Session>) => void;
    removeSession: (sessionId: string) => void;
    clearAllSessions: () => void;
    selectTrace: (traceId: string | null) => void;
    clearResults: () => void;

    // Annotation queue actions
    refreshAnnotationQueues: () => Promise<void>;
    setCurrentAnnotationQueueId: (id: string | null) => void;

    // Builder actions
    setBuilderEvalSet: (evalSet: EvalSet | null) => void;
    updateEvalSetMetadata: (metadata: Partial<EvalSetMetadata>) => void;
    updateEvalCase: (caseIndex: number, evalCase: EvalCase) => void;
    addEvalCase: (evalCase: EvalCase) => void;
    removeEvalCase: (caseIndex: number) => void;
  };
}

export const TraceContext = createContext<TraceContextType | undefined>(undefined);

export const useTraceContext = () => {
  const context = useContext(TraceContext);
  if (!context) {
    throw new Error('useTraceContext must be used within TraceProvider');
  }
  return context;
};
